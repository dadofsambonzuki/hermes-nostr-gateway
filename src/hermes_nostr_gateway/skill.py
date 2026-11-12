"""The repository's own agent skill, and installing it where Hermes reads skills.

The skill is the generic half of what makes a fresh install fast: the verbs, the failure
vocabulary and the traps, with placeholders where a box's ids go. The repository is the
canonical copy (`skills/nostr-gateway/`); a wheel carries the same tree as package data so
`hng skill install` works from an installed build too.

Nothing here touches the operator's own skills: the install only ever writes
`<hermes home>/skills/nostr-gateway/`, or the profile's copy of it, and an existing,
different copy is refused unless `--force` is asked for.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

#: The skill's directory name, and the one `$HERMES_HOME/skills` entry it owns.
NAME = "nostr-gateway"


class SkillError(RuntimeError):
    """The skill cannot be found or installed; the message says what to change."""


def bundled_dir() -> Path:
    """Where this build keeps the skill: package data first, then the repository tree.

    A checkout has `skills/` at the root, three levels above this module's own directory;
    an installed wheel has the same files copied in beside the package (see pyproject's
    force-include), which is the copy that wins because it always exists in a build.
    """
    here = Path(__file__).resolve().parent
    candidates = [here / "skills" / NAME]
    candidates.extend(parent / "skills" / NAME for parent in here.parents)
    for candidate in candidates:
        if (candidate / "SKILL.md").is_file():
            return candidate
    raise SkillError(
        "the bundled skill is missing from this build (expected skills/nostr-gateway/"
        "SKILL.md beside the repository or the package); reinstall hermes-nostr-gateway")


def content() -> str:
    """`SKILL.md` exactly as shipped, for `hng skill install --print`."""
    try:
        return (bundled_dir() / "SKILL.md").read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillError(f"cannot read the bundled skill: {exc.strerror or exc}") from None


def hermes_home() -> Path:
    """`$HERMES_HOME`, then `~/.hermes` — the same rule the rest of the repo uses."""
    return Path(os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")).absolute()


def target_dir(profile: str | None = None) -> Path:
    """Where an install goes: the shared skills tree, or one profile's own.

    A profile's skills tree is used only when `--profile` names one; the default is the
    skills directory every session of the default profile reads.
    """
    home = hermes_home()
    name = str(profile or "").strip()
    if name:
        return home / "profiles" / name / "skills" / NAME
    return home / "skills" / NAME


@dataclass(frozen=True)
class Install:
    """What an install did, in a shape the CLI can print and a test can assert."""

    path: Path
    action: str            # "installed" (files written) or "current" (nothing to do)
    written: tuple[str, ...]
    unchanged: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {"path": str(self.path), "action": self.action,
                "written": list(self.written), "unchanged": list(self.unchanged)}


@dataclass(frozen=True)
class File:
    """One path in the installed tree, and the same path in this build's tree.

    `state` is derived rather than stored: a file both trees carry is `same` or `differs`,
    one only the build carries is `missing`, and one only the install carries is `extra` --
    a file an older build shipped, or one the operator added.
    """

    name: str
    bundled_hash: str = ""
    installed_hash: str = ""

    @property
    def state(self) -> str:
        if not self.installed_hash:
            return "missing"
        if not self.bundled_hash:
            return "extra"
        return "same" if self.bundled_hash == self.installed_hash else "differs"

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "state": self.state,
                "bundled_hash": self.bundled_hash, "installed_hash": self.installed_hash}


@dataclass(frozen=True)
class Status:
    """The installed skill as it stands, and whether it is this build's.

    The same question `adapter status` asks of the plugin copy, one level up: an agent reads
    the skill it was given, and nothing tells it when that text is older than the daemon it
    is driving. `applicable` is False for a build that carries no bundled skill (there is
    nothing to compare, which is reported and not a failure); `problems` are the hard
    answers -- a copy that exists but cannot be read.
    """

    installed: Path
    bundled: Path | None = None
    files: tuple[File, ...] = ()
    problems: tuple[str, ...] = ()
    reason: str = ""

    @property
    def applicable(self) -> bool:
        """False when this build carries no bundled skill to compare against."""
        return self.bundled is not None

    @property
    def equal(self) -> bool:
        """Every file both trees carry hashes the same, and nothing could not be read."""
        return (self.applicable and not self.problems
                and all(item.state == "same" for item in self.files))

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.files if item.state == "missing")

    @property
    def differing(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.files if item.state == "differs")

    @property
    def extra(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.files if item.state == "extra")

    @property
    def ok(self) -> bool:
        """Every file the build ships is present and identical. An extra does not fail it.

        `install` only ever writes files the build ships, so it cannot remove one an older
        build left behind: a failure with no command behind it is worse than a line an
        operator can act on. `equal` stays the strict answer -- the two trees are identical.
        """
        return (not self.problems
                and (not self.applicable or not (self.missing or self.differing)))

    def fix(self) -> str:
        """What to type, in the order that matters; empty when there is nothing to do."""
        if not self.applicable:
            # `ok` is True here (there is no copy to be wrong) while this line names the
            # real fault, a build without its bundled skill. Left as it is -- a built tree
            # always ships it -- but exit 0 and this advice do not agree.
            return ("reinstall hermes-nostr-gateway: this build carries no bundled skill "
                    "to install")
        if self.problems:
            return "fix what each problem names, then re-run `hng skill status`"
        steps: list[str] = []
        if self.differing and self.missing:
            steps.append("run `hng skill install --force` once: it writes this build's copy "
                         "over the differing file(s), writes the missing ones, and refuses "
                         "an edited file without the flag")
        elif self.differing:
            steps.append("run `hng skill install --force` to write this build's copy over "
                         "the differing file(s) -- install refuses an edited copy without it")
        elif self.missing:
            steps.append("run `hng skill install` to write the missing file(s)")
        if self.extra:
            steps.append("`hng skill install` never removes a file, so delete any it no "
                         "longer ships by hand")
        return "; ".join(steps)

    def detail(self) -> str:
        """One sentence: the verdict, both paths, and what is wrong when something is."""
        if not self.applicable:
            return self.reason
        if self.problems:
            return "; ".join(self.problems)
        if self.ok:
            base = (f"{self.installed} matches this build's skill "
                    f"({len(self.files)} file(s))")
            if self.extra:
                base += (f", plus {len(self.extra)} it does not ship: "
                         + ", ".join(self.extra))
            return base
        parts: list[str] = []
        if self.differing:
            parts.append("differs: " + ", ".join(self.differing))
        if self.missing:
            parts.append("missing: " + ", ".join(self.missing))
        if self.extra:
            parts.append("also present, not shipped by this build: "
                         + ", ".join(self.extra))
        if self.fix():
            parts.append(self.fix())
        return f"{self.installed} is not this build's skill -- " + "; ".join(parts)

    def lines(self) -> list[str]:
        """The same facts as `hng skill status` prints them: both trees, then the verdict."""
        if not self.applicable:
            return [self.reason]
        out = [f"bundled:   {self.bundled}", f"installed: {self.installed}"]
        for item in self.files:
            if item.state == "same":
                out.append(f"  {item.name}  same (sha256 {item.installed_hash})")
            elif item.state == "differs":
                out.append(f"  {item.name}  differs: installed sha256 {item.installed_hash}, "
                           f"bundled sha256 {item.bundled_hash}")
            elif item.state == "missing":
                out.append(f"  {item.name}  missing: no installed copy "
                           f"(bundled sha256 {item.bundled_hash})")
            else:
                out.append(f"  {item.name}  extra: installed sha256 {item.installed_hash}, "
                           "this build does not ship it")
        out.extend(f"problem: {problem}" for problem in self.problems)
        if self.ok:
            out.append(f"verdict: the installed skill is this build's "
                       f"({len(self.files)} file(s))")
        elif self.problems:
            out.append("verdict: the installed skill cannot be proven this build's -- "
                       + self.fix())
        else:
            out.append(f"verdict: the installed skill is not this build's -- {self.fix()}")
        return out

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "applicable": self.applicable,
            "equal": self.equal,
            "bundled": str(self.bundled) if self.bundled else None,
            "installed": str(self.installed),
            "files": [item.as_dict() for item in self.files],
            "missing": list(self.missing),
            "differing": list(self.differing),
            "extra": list(self.extra),
            "problems": list(self.problems),
            "detail": self.detail(),
            "fix": self.fix(),
        }


def _files(root: Path) -> list[Path]:
    return sorted((path for path in root.rglob("*") if path.is_file()),
                  key=lambda path: str(path.relative_to(root)))


def _link(path: Path) -> str:
    """Where a symlink points, for a problem line.

    A link whose target cannot even be read is still a link this build did not write, so
    say that much rather than raising: the caller is reporting a problem, not diagnosing one.
    """
    try:
        return str(os.readlink(path))
    except OSError as exc:
        return f"an unreadable target ({exc.strerror or exc})"


def _walk(root: Path) -> tuple[set[str] | None, list[str]]:
    """The files under `root` by relative name, and what could not be read.

    `None` for the names means the tree itself could not be listed (a copy owned by another
    user, permissions tightened under it): the caller reports that instead of calling every
    path in it `missing`, which is a claim about a tree nobody can look into. `pathlib`'s
    walk swallows a listing error, so the root is probed first rather than inferred. A tree
    that lists but holds a path that cannot be inspected keeps its other names and carries
    the path in the problems.
    """
    try:
        with os.scandir(root):
            pass
    except OSError as exc:
        return None, [f"{root} cannot be listed ({exc.strerror or exc})"]
    names: set[str] = set()
    problems: list[str] = []
    for path in root.rglob("*"):
        try:
            if path.is_file():
                names.add(str(path.relative_to(root)))
        except OSError as exc:
            problems.append(f"{path} cannot be inspected ({exc.strerror or exc})")
    return names, problems


def install(profile: str | None = None, *, force: bool = False) -> Install:
    """Copy the bundled skill into Hermes, idempotently.

    A file that already matches is left alone (a second install writes nothing and still
    succeeds). A file that differs is refused unless `force` is set: the skill may have
    been edited in place by the operator, and silently replacing that would lose their
    edits. Refusing is all-or-nothing — nothing is written when any file conflicts.
    """
    source = bundled_dir()
    destination = target_dir(profile)
    written: list[str] = []
    unchanged: list[str] = []
    conflicts: list[str] = []
    for path in _files(source):
        relative = path.relative_to(source)
        target = destination / relative
        wanted = path.read_bytes()
        if target.is_file():
            try:
                if target.read_bytes() == wanted:
                    unchanged.append(str(relative))
                    continue
            except OSError:
                pass
            if not force:
                conflicts.append(str(relative))
                continue
        written.append(str(relative))
    if conflicts:
        raise SkillError(
            f"{destination} already holds a different {', '.join(conflicts)}; "
            "re-run with --force to replace it")
    for relative in written:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, target)
    return Install(path=destination, action="installed" if written else "current",
                   written=tuple(written), unchanged=tuple(unchanged))


def _digest(path: Path) -> str:
    """The file's SHA-256 as hex. A read failure is the caller's to report, not to raise."""
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(block)
    return hasher.hexdigest()


def status(profile: str | None = None, *, installed: str | Path | None = None) -> Status:
    """Hash both trees and say whether the installed skill is this build's.

    Every path this build ships is looked for in the install, and every path the install
    carries is looked for in this build, so a file only one side has is named rather than
    missed. A copy that exists but cannot be read -- one owned by another user, a symlink
    that resolves nowhere -- is a `problems` entry, because a copy that cannot be read
    cannot be proven equal and a status that raises reports nothing at all. A tree that
    cannot be listed at all is one problem for the tree, not a `missing` claim for each
    path that may well be there.

    `installed` overrides the destination (the `--installed` flag); without it the answer is
    about the same tree `install` would write, so the two commands cannot disagree.
    """
    if installed is not None:
        target = Path(os.path.expandvars(os.path.expanduser(str(installed)))).absolute()
    else:
        target = target_dir(profile)
    try:
        source = bundled_dir()
    except SkillError as exc:
        return Status(installed=target, reason=f"{exc}; so there is no bundled copy to compare")
    problems: list[str] = []
    if target.exists() and not target.is_dir():
        problems.append(f"{target} exists and is not a directory")
    shipped, unreadable = _walk(source)
    problems.extend(unreadable)
    present: set[str] = set()
    if target.is_dir():
        listed, unreadable = _walk(target)
        problems.extend(unreadable)
        if listed is None:
            # Not one file can be named in the copy, so every shipped path would read as
            # `missing` -- a claim about a tree nobody can look into, and the install that
            # would clear it cannot read the tree either.
            return Status(installed=target, bundled=source, problems=tuple(problems))
        present = listed
    files: list[File] = []
    for name in sorted((shipped or set()) | present):
        hashes: dict[str, str] = {"bundled": "", "installed": ""}
        readable = True
        for side, root in (("bundled", source), ("installed", target)):
            path = root / name
            try:
                # A link that resolves to nothing (or to a directory) reads as a missing
                # file, and the `install` that fixes a missing file would open the link's
                # target and raise. It is a problem rather than an absence, and install
                # cannot repair it: the link has to go first.
                if side == "installed" and path.is_symlink() and not path.is_file():
                    readable = False
                    problems.append(f"the installed {path} is a symlink to {_link(path)}, "
                                    "which is not a file; remove it, then re-run "
                                    "`hng skill install`")
                    continue
                if path.is_file():
                    hashes[side] = _digest(path)
            except OSError as exc:
                readable = False
                problems.append(f"the {side} {path} is unreadable "
                                f"({exc.strerror or exc})")
        # A file that could not be read is in `problems` and nowhere else: a state word
        # derived from a missing hash would call it `extra` and be wrong.
        if readable:
            files.append(File(name, hashes["bundled"], hashes["installed"]))
    return Status(installed=target, bundled=source, files=tuple(files),
                  problems=tuple(problems))
