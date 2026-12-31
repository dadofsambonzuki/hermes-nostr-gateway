"""PR preview environments: config, build isolation, serving, lifecycle and the CLI.

A preview is a static build of a PR tip served at a capability URL. These tests drive the
real pieces where it matters: a git sandbox for fetch/archive, real shell commands for the
build, real bubblewrap where the host has it (so the home and gateway files are proved out of
reach), a real HTTP server over loopback for access control, and the ngit pass for the
create/revise/retire transitions.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import nostr_sdk as sdk
import pytest
import yaml

from git_sandbox import git as sandbox_git
from git_sandbox import make_clone
from hermes_nostr_gateway import (
    cli,
    ngit,
    ngit_config,
    ngit_fold,
    ngit_labels,
    ngit_verdict,
    previews,
)
from hermes_nostr_gateway.ngit_config import PreviewConfig
from hermes_nostr_gateway.preview_server import PreviewServer, safe_request_path
from hermes_nostr_gateway.store import Store
from test_ngit import (
    BOARD,
    REVIEW_HEX,
    SELF_HEX,
    STRANGER_HEX,
    TRUSTED_HEX,
    Harness,
    event_id,
    make_pr,
)

PR_ID = "ab" * 32
TASK_ID = "t_abcd1234"
PUBLIC = "https://preview.example/mastery"

BUILD_OK = (
    "mkdir -p dist/assets && cp app.txt dist/index.html"
    " && cp asset.css dist/assets/app.css && printf built > dist/assets/app.js"
)
BUILD_FAILS_ON_FAIL = (
    "if grep -q fail app.txt 2>/dev/null; then echo 'boom from build' >&2;"
    " mkdir -p dist; echo stale > dist/index.html; exit 3; fi; " + BUILD_OK
)


class FakeBoard:
    """The one method a preview uses: append a comment to a card."""

    def __init__(self):
        self.comments: list[tuple[str, str, str]] = []

    def comment(self, task_id: str, author: str, body: str) -> int:
        self.comments.append((task_id, author, body))
        return len(self.comments)


class FakePrComments:
    """The PR-root comment publisher: records what would be published and can refuse."""

    def __init__(self, deliver: bool = True):
        self.calls: list[tuple[str, str, str]] = []
        self.deliver = deliver

    def __call__(self, pr_id: str, body: str, *, author: str = "") -> bool:
        self.calls.append((pr_id, body, author))
        return self.deliver


class Repo:
    """A live clone plus a second clone that publishes commits to `pr/widget` on origin."""

    def __init__(self, tmp_path: Path):
        (tmp_path / "git").mkdir(parents=True, exist_ok=True)
        self.sb = make_clone(tmp_path / "git")
        self.repo = self.sb.repo
        self.other = tmp_path / "git" / "other"
        sandbox_git(tmp_path / "git", "clone", "-q", str(self.sb.origin), str(self.other))
        sandbox_git(self.other, "checkout", "-qb", "pr/widget")
        self.tip = self.commit_push({"app.txt": "v1\n", "asset.css": "body{}\n"})

    def commit_push(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.other / name).write_text(text, encoding="utf-8")
        sandbox_git(self.other, "add", *files)
        sandbox_git(self.other, "commit", "-qm", "change " + ",".join(sorted(files)))
        tip = sandbox_git(self.other, "rev-parse", "HEAD").stdout.strip()
        sandbox_git(self.other, "push", "-q", "origin", "HEAD:refs/heads/pr/widget")
        return tip

    def has_commit(self, tip: str) -> bool:
        done = subprocess.run(["git", "-C", str(self.repo), "cat-file", "-e", tip],
                              capture_output=True, text=True)
        return done.returncode == 0


def make_preview_config(**overrides) -> PreviewConfig:
    values = {
        "name": "mastery",
        "command": BUILD_OK,
        "output": "dist",
        "public_url": PUBLIC,
        "sandbox": "none",
        "timeout_s": 20,
        "max_output_mb": 5,
        "retention_hours": 24,
    }
    values.update(overrides)
    return PreviewConfig(**values)


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.fixture()
def store(tmp_path: Path):
    handle = Store(tmp_path / "gateway.db")
    yield handle
    handle.close()


# -- configuration ------------------------------------------------------------


def test_config_parses_a_repositorys_build_command_output_and_url():
    cfg = ngit_config.BridgeConfig.from_config({
        "previews": {
            "mastery": {
                "build": {"command": "npm ci && npm run build", "output": "dist"},
                "public_url": "https://preview.example/mastery/",
                "timeout_s": 120,
                "max_output_mb": 64,
                "max_log_bytes": 4096,
                "retention_hours": 12,
                "env": {"PUBLIC_FLAG": "yes"},
            },
            "missing-url": {"build": {"command": "make"}},
            "bad-output": {"build": {"command": "make", "output": "../escape"},
                           "public_url": "https://preview.example/x"},
            "no-command": {"public_url": "https://preview.example/y"},
            "not-http": {"build": {"command": "make"}, "public_url": "ftp://bad"},
        }
    })
    assert [preview.name for preview in cfg.previews] == ["mastery"]
    p = cfg.previews[0]
    assert p.command == "npm ci && npm run build"
    assert p.output == "dist"
    assert p.public_url == "https://preview.example/mastery"
    # Defaults are the private, bounded ones.
    assert p.access == "token"
    assert p.sandbox == "bwrap"
    assert p.timeout_s == 120 and p.max_output_mb == 64 and p.max_log_bytes == 4096
    assert p.retention_hours == 12
    assert p.environment() == {"PUBLIC_FLAG": "yes"}


def test_config_defaults_and_disable_switch():
    cfg = ngit_config.BridgeConfig.from_config({"previews": {
        "web": {"build": {"command": "true"}, "public_url": "https://preview.example/web"},
        "off": {"build": {"command": "true"}, "public_url": "https://preview.example/off",
                "enabled": False},
    }})
    by_name = {p.name: p for p in cfg.previews}
    assert by_name["web"].output == "dist"
    assert by_name["web"].retention_hours == 168
    assert by_name["web"].builds_per_pass == 2
    target = ngit_config.Target(conversation="", repo=Path("/tmp/project-web"), board="b",
                                project="web")
    assert ngit_config.preview_for(cfg, target) is by_name["web"]
    off_target = ngit_config.Target(conversation="", repo=Path("/tmp/off"), board="b",
                                    project="off")
    assert ngit_config.preview_for(cfg, off_target) is None


def test_preview_url_shape_is_pr_and_token_with_no_tip():
    cfg = make_preview_config()
    url, path, rel = previews.preview_urls(cfg, PR_ID, "tok-123")
    assert url == f"{PUBLIC}/p/abababab/tok-123/"
    assert path == "/mastery/p/abababab/tok-123/"
    assert rel == "p/abababab/tok-123"
    # The tip is not in the URL: the link is stable for the PR's life.
    assert "c" * 8 not in url
    public = make_preview_config(access="none")
    url_none, _path, rel_none = previews.preview_urls(public, PR_ID, "tok-123")
    assert url_none == f"{PUBLIC}/p/abababab/"
    assert rel_none == "p/abababab"
    assert previews.short_url(url) == f"{PUBLIC}/p/abababab/<token>/"
    assert previews.parse_listen("127.0.0.1:8477") == ("127.0.0.1", 8477)
    with pytest.raises(previews.PreviewError):
        previews.parse_listen("no-port")


def test_pr_comment_publisher_signs_a_kind_1111_comment_on_the_pr_root():
    keys = sdk.Keys.generate()
    sent: list[tuple[dict, tuple[str, ...], str | None]] = []

    def fake_publish(event, relays, secret=None):
        sent.append((dict(event), tuple(relays), secret))
        return {relay: (True, None) for relay in relays}

    publisher = previews.PrCommentPublisher(
        ["wss://relay.example"], secret=keys.secret_key().to_hex(),
        publish=fake_publish, now=lambda: 1_800_000_000)
    body = f"preview ready: {PUBLIC}/p/abababab/tok-123/\nPR abababab tip cccccccc · 0.1 MB"

    assert publisher(PR_ID, body, author=TRUSTED_HEX)

    event, relays, _secret = sent[0]
    assert event["kind"] == 1111
    assert event["content"] == body
    assert event["pubkey"] == keys.public_key().to_hex(), "signed by the gateway identity"
    assert ["E", PR_ID] in event["tags"] and ["K", "1618"] in event["tags"]
    assert ["P", TRUSTED_HEX] in event["tags"] and ["p", TRUSTED_HEX] in event["tags"]
    assert relays == ("wss://relay.example",)
    assert sdk.Event.from_json(json.dumps(event)).verify()


def test_preview_comment_does_not_unseat_an_approval_as_newest_verdict():
    tip = "c" * 40
    approval = {
        "kind": 1111, "id": "a" * 64, "pubkey": REVIEW_HEX, "created_at": 1000,
        "content": f"## Verdict: approve\n\nLooks good.\n\nTip: {tip}", "tags": [],
    }
    record = {"pr_id": PR_ID, "url": f"{PUBLIC}/p/abababab/tok-123/", "tip": tip,
              "size_bytes": 2048}
    preview_comment = {
        "kind": 1111, "id": "b" * 64, "pubkey": SELF_HEX, "created_at": 2000,
        "content": previews._pr_comment_message(record), "tags": [],
    }

    found = ngit_labels.newest_verdict([approval, preview_comment],
                                       [REVIEW_HEX, SELF_HEX])
    assert found is not None and found.label == ngit_labels.APPROVED
    assert found.event_id == approval["id"], "the newer prose comment is skipped"

    view = {
        "author": TRUSTED_HEX, "tip": tip,
        "comments": [
            {"id": approval["id"], "author": REVIEW_HEX, "body": approval["content"],
             "created_at": 1000},
            {"id": preview_comment["id"], "author": SELF_HEX,
             "body": preview_comment["content"], "created_at": 2000},
        ],
        "ci": {"runs": [{"commit": tip, "conclusion": "success"}]},
    }
    authorship = ngit_verdict.check_authorship(
        view, reviewers=[REVIEW_HEX, SELF_HEX], tip=tip)
    assert authorship.verdict is not None and authorship.verdict.event_id == approval["id"]
    assert authorship.label == ngit_labels.APPROVED
    assert authorship.ok, authorship.why


# -- building -----------------------------------------------------------------


def test_build_fetches_the_pr_tip_and_builds_into_a_private_preview(tmp_path, repo, store):
    board = FakeBoard()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews", board=board)
    assert not repo.has_commit(repo.tip), "the live clone has not fetched the PR branch"

    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", subject="Demo",
                           task_id=TASK_ID, board="gateway")

    assert result.ok and result.status == "ready"
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "ready"
    assert row["tip"] == repo.tip
    assert row["token"] and len(row["token"]) >= 32
    assert row["url"] == f"{PUBLIC}/p/abababab/{row['token']}/"
    assert row["url_path"] == f"/mastery/p/abababab/{row['token']}/"
    assert row["rel_path"] == f"p/abababab/{row['token']}"
    assert repo.tip[:8] not in row["url"], "the tip is not in the stable URL"
    assert repo.has_commit(repo.tip), "the build fetched the tip from origin"
    out = Path(row["dir"]) / "out"
    assert (out / "index.html").read_text() == "v1\n"
    assert (out / "assets" / "app.css").read_text() == "body{}\n"
    assert not (Path(row["dir"]) / "work").exists(), "the snapshot is disposable"
    assert board.comments and board.comments[0][0] == TASK_ID
    assert row["url"] in board.comments[0][2]
    assert row["announced"] == f"{repo.tip}:ready"

    # A second build of the same tip is a no-op, not a second comment.
    again = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID,
                          board="gateway")
    assert again.ok and again.url == result.url
    assert len(board.comments) == 1


def test_revision_rebuilds_at_the_same_stable_url_and_keeps_the_token(tmp_path, repo, store):
    board = FakeBoard()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews", board=board)
    first = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    token = store.preview_get("repo-key", PR_ID)["token"]

    tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{color:red}\n"})
    second = manager.build(PR_ID, tip=tip2, branch="pr/widget", task_id=TASK_ID)

    assert second.ok
    assert repo.tip[:8] != tip2[:8]
    assert second.url == f"{PUBLIC}/p/abababab/{token}/"
    assert first.url == second.url, "a revision serves the same stable URL"
    row = store.preview_get("repo-key", PR_ID)
    assert row["token"] == token and row["tip"] == tip2
    assert row["url"] == second.url and row["tip"] == tip2
    assert (Path(row["dir"]) / "out" / "index.html").read_text() == "v2\n"
    assert len(board.comments) == 2 and second.url in board.comments[1][2]


def test_build_comments_the_stable_link_on_the_pr_once(tmp_path, repo, store):
    board = FakeBoard()
    pr_comments = FakePrComments()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews", board=board,
        pr_comment=pr_comments)
    first = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID,
                          author=TRUSTED_HEX)

    assert first.ok
    row = store.preview_get("repo-key", PR_ID)
    url = f"{PUBLIC}/p/abababab/{row['token']}/"
    assert row["url"] == url and row["pr_announced"] == url
    assert len(pr_comments.calls) == 1
    pr_id, body, author = pr_comments.calls[0]
    assert pr_id == PR_ID and author == TRUSTED_HEX
    assert body.splitlines()[0] == f"preview ready: {url}"
    assert repo.tip[:8] in body and "MB" in body
    assert len(board.comments) == 1, "the card comment stays as it was"

    # A second commit rebuilds the same stable URL: the card gets its per-tip comment, the
    # PR gets no second comment because its link still names the same URL.
    tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{color:red}\n"})
    second = manager.build(PR_ID, tip=tip2, branch="pr/widget", task_id=TASK_ID,
                           author=TRUSTED_HEX)
    assert second.ok and second.url == url
    assert len(pr_comments.calls) == 1
    assert len(board.comments) == 2
    row = store.preview_get("repo-key", PR_ID)
    assert row["tip"] == tip2 and row["pr_announced"] == url


def test_token_rotation_after_expiry_comments_the_new_url(tmp_path, repo, store):
    clock = [1_000_000]
    pr_comments = FakePrComments()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(retention_hours=1), root=tmp_path / "previews",
        pr_comment=pr_comments, now=lambda: clock[0])
    manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    first = store.preview_get("repo-key", PR_ID)
    url1, token1 = first["url"], first["token"]
    assert first["pr_announced"] == url1 and len(pr_comments.calls) == 1

    manager.expire(now=clock[0] + 3601)
    tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{}\n"})
    result = manager.build(PR_ID, tip=tip2, branch="pr/widget", task_id=TASK_ID)

    assert result.ok
    row = store.preview_get("repo-key", PR_ID)
    assert row["token"] != token1
    assert row["url"] != url1 and row["url"] == f"{PUBLIC}/p/abababab/{row['token']}/"
    assert len(pr_comments.calls) == 2
    assert row["url"] in pr_comments.calls[1][1]
    assert row["pr_announced"] == row["url"]


def test_pr_announcement_is_recorded_only_when_a_relay_takes_it(tmp_path, repo, store):
    pr_comments = FakePrComments(deliver=False)
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews",
        pr_comment=pr_comments)
    manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "ready"
    assert row["pr_announced"] is None, "a refused comment is not recorded as announced"

    # With no earlier announcement, the next successful build tries again.
    pr_comments.deliver = True
    tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{}\n"})
    manager.build(PR_ID, tip=tip2, branch="pr/widget", task_id=TASK_ID)
    row = store.preview_get("repo-key", PR_ID)
    assert len(pr_comments.calls) == 2
    assert row["pr_announced"] == row["url"]


def test_failed_build_clears_output_and_advertises_no_url(tmp_path, repo, store):
    board = FakeBoard()
    pr_comments = FakePrComments()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=BUILD_FAILS_ON_FAIL),
        root=tmp_path / "previews", board=board, pr_comment=pr_comments)
    good = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    assert good.ok
    assert len(pr_comments.calls) == 1
    old_dir = Path(store.preview_get("repo-key", PR_ID)["dir"])

    failing = repo.commit_push({"app.txt": "fail\n"})
    result = manager.build(PR_ID, tip=failing, branch="pr/widget", task_id=TASK_ID)

    assert not result.ok and result.status == "failed"
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed"
    assert row["url"] == "" and row["url_path"] == "" and row["rel_path"] == ""
    assert "exited 3" in row["error"]
    assert "boom from build" in row["log_tail"]
    assert not (old_dir / "out").exists(), "the previous tip's output is gone on failure"
    failure_body = board.comments[-1][2]
    assert "failed" in failure_body and "boom from build" in failure_body
    assert "https://" not in failure_body, "a failed build advertises no preview URL"
    assert len(pr_comments.calls) == 1, "failures stay on the card only"

    # The same failing tip is not announced again (and the pass does not retry it).
    before = len(board.comments)
    again = manager.build(PR_ID, tip=failing, branch="pr/widget", task_id=TASK_ID)
    assert not again.ok
    assert len(board.comments) == before
    assert len(pr_comments.calls) == 1


# -- snapshots and the entry page ---------------------------------------------


THEME_BUILD = "mkdir -p dist && cp theme/layouts/index.html dist/index.html"


def _theme_repo(tmp_path: Path, *, url: str | None = None) -> tuple[Repo, str]:
    """A Repo whose PR tip adds a `theme` submodule backed by a real theme repository."""
    repo = Repo(tmp_path)
    git_dir = tmp_path / "git"
    theme_origin = git_dir / "theme-origin.git"
    sandbox_git(git_dir, "init", "--bare", "-b", "main", str(theme_origin))
    theme_work = git_dir / "theme-work"
    sandbox_git(git_dir, "clone", "-q", str(theme_origin), str(theme_work))
    sandbox_git(theme_work, "checkout", "-qb", "main")
    (theme_work / "layouts").mkdir()
    (theme_work / "layouts" / "index.html").write_text("theme layout\n", encoding="utf-8")
    sandbox_git(theme_work, "add", "layouts/index.html")
    sandbox_git(theme_work, "commit", "-qm", "theme layout")
    theme_sha = sandbox_git(theme_work, "rev-parse", "HEAD").stdout.strip()
    sandbox_git(theme_work, "push", "-q", "origin", "HEAD:refs/heads/main")
    theme_url = url or theme_origin.as_uri()
    (repo.other / ".gitmodules").write_text(
        f'[submodule "theme"]\n\tpath = theme\n\turl = {theme_url}\n', encoding="utf-8")
    sandbox_git(repo.other, "add", ".gitmodules")
    sandbox_git(repo.other, "update-index", "--add", "--cacheinfo",
                f"160000,{theme_sha},theme")
    sandbox_git(repo.other, "commit", "-qm", "add theme submodule")
    tip = sandbox_git(repo.other, "rev-parse", "HEAD").stdout.strip()
    sandbox_git(repo.other, "push", "-q", "origin", "HEAD:refs/heads/pr/widget")
    return repo, tip


def _nested_theme_repo(tmp_path: Path) -> tuple[Repo, str]:
    """A Repo whose PR tip adds `themes/parent`, which itself has a `sub` submodule."""
    repo = Repo(tmp_path)
    git_dir = tmp_path / "git"

    nested_origin = git_dir / "nested-origin.git"
    sandbox_git(git_dir, "init", "--bare", "-b", "main", str(nested_origin))
    nested_work = git_dir / "nested-work"
    sandbox_git(git_dir, "clone", "-q", str(nested_origin), str(nested_work))
    sandbox_git(nested_work, "checkout", "-qb", "main")
    (nested_work / "child.txt").write_text("nested content\n", encoding="utf-8")
    sandbox_git(nested_work, "add", "child.txt")
    sandbox_git(nested_work, "commit", "-qm", "nested content")
    nested_sha = sandbox_git(nested_work, "rev-parse", "HEAD").stdout.strip()
    sandbox_git(nested_work, "push", "-q", "origin", "HEAD:refs/heads/main")

    parent_origin = git_dir / "parent-origin.git"
    sandbox_git(git_dir, "init", "--bare", "-b", "main", str(parent_origin))
    parent_work = git_dir / "parent-work"
    sandbox_git(git_dir, "clone", "-q", str(parent_origin), str(parent_work))
    sandbox_git(parent_work, "checkout", "-qb", "main")
    (parent_work / "layouts").mkdir()
    (parent_work / "layouts" / "index.html").write_text("theme layout\n", encoding="utf-8")
    (parent_work / ".gitmodules").write_text(
        f'[submodule "sub"]\n\tpath = sub\n\turl = {nested_origin.as_uri()}\n',
        encoding="utf-8")
    sandbox_git(parent_work, "add", ".gitmodules", "layouts/index.html")
    sandbox_git(parent_work, "update-index", "--add", "--cacheinfo",
                f"160000,{nested_sha},sub")
    sandbox_git(parent_work, "commit", "-qm", "parent layout with nested submodule")
    parent_sha = sandbox_git(parent_work, "rev-parse", "HEAD").stdout.strip()
    sandbox_git(parent_work, "push", "-q", "origin", "HEAD:refs/heads/main")

    (repo.other / ".gitmodules").write_text(
        f'[submodule "parent"]\n\tpath = themes/parent\n\turl = {parent_origin.as_uri()}\n',
        encoding="utf-8")
    sandbox_git(repo.other, "add", ".gitmodules")
    sandbox_git(repo.other, "update-index", "--add", "--cacheinfo",
                f"160000,{parent_sha},themes/parent")
    sandbox_git(repo.other, "commit", "-qm", "add parent submodule with a nested submodule")
    tip = sandbox_git(repo.other, "rev-parse", "HEAD").stdout.strip()
    sandbox_git(repo.other, "push", "-q", "origin", "HEAD:refs/heads/pr/widget")
    return repo, tip


def _init_module_store(repo: Repo, tip: str, *, recursive: bool = False) -> None:
    """Populate the live clone's module store the way an operator checkout has it."""
    sandbox_git(repo.repo, "fetch", "-q", "origin", "pr/widget")
    sandbox_git(repo.repo, "checkout", "-q", tip)
    args = ["-c", "protocol.file.allow=always", "submodule", "update", "--init"]
    if recursive:
        args.append("--recursive")
    sandbox_git(repo.repo, *args)
    sandbox_git(repo.repo, "checkout", "-q", "master")


def test_snapshot_includes_a_submodule_from_the_checkouts_module_store(tmp_path, store):
    repo, tip = _theme_repo(tmp_path)
    _init_module_store(repo, tip)
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=THEME_BUILD), root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=tip, branch="pr/widget")
    assert result.ok, result.error
    row = store.preview_get("repo-key", PR_ID)
    assert (Path(row["dir"]) / "out" / "index.html").read_text() == "theme layout\n"


def test_snapshot_fetches_an_uninitialised_submodule_from_its_url(tmp_path, store,
                                                                   monkeypatch):
    repo, tip = _theme_repo(tmp_path)
    # The submodule's origin in this test is a local bare repo and the snapshot policy
    # refuses file:// remotes; allow the file transport just for the fetch mechanics.
    monkeypatch.setattr(previews, "_SUBMODULE_SCHEMES",
                        (*previews._SUBMODULE_SCHEMES, "file"))
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=THEME_BUILD), root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=tip, branch="pr/widget")
    assert result.ok, result.error
    row = store.preview_get("repo-key", PR_ID)
    assert (Path(row["dir"]) / "out" / "index.html").read_text() == "theme layout\n"
    assert not list(Path(row["dir"]).glob(".submodule-*")), "fetch scratch is cleaned up"


def test_snapshot_refuses_a_local_file_submodule_url(tmp_path, store):
    repo, tip = _theme_repo(tmp_path)
    board = FakeBoard()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=THEME_BUILD), root=tmp_path / "previews",
        board=board)
    result = manager.build(PR_ID, tip=tip, branch="pr/widget", task_id=TASK_ID)
    assert not result.ok and result.status == "failed"
    assert "submodule 'theme'" in result.error and "file://" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""
    assert not (Path(row["dir"]) / "out").exists()
    body = board.comments[-1][2]
    assert "submodule 'theme'" in body and "https://" not in body


def test_snapshot_refuses_a_submodule_fetch_when_network_is_disabled(tmp_path, store):
    repo, tip = _theme_repo(tmp_path)
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=THEME_BUILD, network=False),
        root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=tip, branch="pr/widget")
    assert not result.ok and result.status == "failed"
    assert "submodule 'theme'" in result.error and "network is disabled" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""


def test_snapshot_fails_loudly_when_a_submodule_cannot_be_fetched(tmp_path, store):
    repo, tip = _theme_repo(tmp_path, url="https://127.0.0.1:1/theme.git")
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=THEME_BUILD), root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=tip, branch="pr/widget")
    assert not result.ok and result.status == "failed"
    assert "submodule 'theme'" in result.error
    assert "could not be fetched from https://127.0.0.1:1/theme.git" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""


def test_snapshot_places_nested_submodule_content_under_its_parent_path(tmp_path, store):
    repo, tip = _nested_theme_repo(tmp_path)
    _init_module_store(repo, tip, recursive=True)
    dest = tmp_path / "snapshot"
    previews.extract_snapshot(repo.repo, tip, dest, max_bytes=8 * 1024 * 1024,
                              network=False)
    assert (dest / "themes" / "parent" / "layouts" / "index.html").read_text() == \
        "theme layout\n"
    assert (dest / "themes" / "parent" / "sub" / "child.txt").read_text() == \
        "nested content\n"
    assert not (dest / "sub").exists(), "nested content does not land at the snapshot root"
    assert not (dest / "child.txt").exists()

    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist && cp themes/parent/layouts/index.html dist/index.html"
                    " && cp themes/parent/sub/child.txt dist/child.txt",
            network=False),
        root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=tip, branch="pr/widget")
    assert result.ok, result.error
    out = Path(store.preview_get("repo-key", PR_ID)["dir"]) / "out"
    assert (out / "index.html").read_text() == "theme layout\n"
    assert (out / "child.txt").read_text() == "nested content\n"


def test_snapshot_fetches_a_nested_submodule_under_its_parent_path(tmp_path, store,
                                                                  monkeypatch):
    repo, tip = _nested_theme_repo(tmp_path)
    sandbox_git(repo.repo, "fetch", "-q", "origin", "pr/widget")
    monkeypatch.setattr(previews, "_SUBMODULE_SCHEMES",
                        (*previews._SUBMODULE_SCHEMES, "file"))
    dest = tmp_path / "snapshot"
    previews.extract_snapshot(repo.repo, tip, dest, max_bytes=8 * 1024 * 1024,
                              network=True)
    assert (dest / "themes" / "parent" / "sub" / "child.txt").read_text() == \
        "nested content\n"
    assert not (dest / "sub").exists(), "nested content does not land at the snapshot root"
    assert not (dest / "child.txt").exists()
    assert not list(tmp_path.glob(".submodule-*")), "fetch scratch is cleaned up"


def test_relative_submodule_urls_resolve_against_the_superprojects_remote():
    base = "https://github.com/luizdepra/nathan-website.git"
    assert previews._resolve_submodule_url(base, "../hugo-coder.git") == \
        "https://github.com/luizdepra/hugo-coder.git"
    assert previews._resolve_submodule_url(base, "./themes/coder") == \
        "https://github.com/luizdepra/nathan-website.git/themes/coder"
    assert previews._resolve_submodule_url("git@github.com:org/site.git", "../theme.git") == \
        "git@github.com:org/theme.git"
    assert previews._resolve_submodule_url(base, "https://example.invalid/x.git") == \
        "https://example.invalid/x.git"
    assert previews._resolve_submodule_url("", "../theme.git") == ""


def test_build_with_an_empty_index_html_fails_instead_of_reporting_ready(
        tmp_path, repo, store):
    board = FakeBoard()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist/articles/a dist/series"
                    " && : > dist/index.html && : > dist/articles/a/index.html"
                    " && printf 'x' > dist/series/index.xml"
                    " && head -c 200000 /dev/zero > dist/blob.bin"),
        root=tmp_path / "previews", board=board)
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    assert not result.ok and result.status == "failed"
    assert "empty index.html" in result.error
    assert "2 of 2 HTML files are 0 bytes" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""
    assert not (Path(row["dir"]) / "out").exists()
    body = board.comments[-1][2]
    assert "empty index.html" in body and "https://" not in body


def test_build_without_an_index_html_fails_instead_of_reporting_ready(tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist/assets && printf 'body{}' > dist/assets/app.css"),
        root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert not result.ok and result.status == "failed"
    assert "no index.html at the output root" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""


def test_retire_and_expire_remove_files_and_stop_advertising(tmp_path, repo, store):
    clock = [1_000_000]
    board = FakeBoard()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(retention_hours=2), root=tmp_path / "previews",
        board=board, now=lambda: clock[0])
    manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    row = store.preview_get("repo-key", PR_ID)
    preview_dir = Path(row["dir"])
    assert preview_dir.is_dir()

    # Not old yet: nothing expires, even in a dry run.
    assert manager.expire(now=clock[0] + 7000) == []
    due = manager.expire(now=clock[0] + 7201, dry_run=True)
    assert [r["pr_id"] for r in due] == [PR_ID]
    assert preview_dir.is_dir(), "a dry run changes nothing"

    expired = manager.expire(now=clock[0] + 7201)
    assert [r["status"] for r in expired] == ["expired"]
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "expired" and row["url"] == ""
    assert not preview_dir.exists()

    retired = manager.retire(PR_ID, "merged")
    assert retired["status"] == "removed" and retired["url"] == ""
    assert manager.retire(PR_ID, "merged")["status"] == "removed"


def test_retire_and_expire_wait_for_a_build_of_the_same_preview(tmp_path, repo, store):
    """The pass must not delete the snapshot a build in another process is reading.

    That race was the observed preview-build failure: a pass retiring the merged PR
    removed the work directory mid-`npm ci`, which surfaced as tar ENOENT warnings and a
    missing package.json rather than as a refusal.
    """
    clock = [1_000_000]
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(retention_hours=2), root=tmp_path / "previews",
        now=lambda: clock[0])
    assert manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False).ok
    preview_dir = Path(store.preview_get("repo-key", PR_ID)["dir"])

    with manager._preview_lock(PR_ID) as acquired:
        assert acquired
        assert manager.retire(PR_ID, "merged") is None
        assert manager.expire(now=clock[0] + 7201) == []
        assert preview_dir.is_dir(), "a teardown must not touch a preview being built"
        assert store.preview_get("repo-key", PR_ID)["status"] == "ready"

    expired = manager.expire(now=clock[0] + 7201)
    assert [row["status"] for row in expired] == ["expired"]
    assert not preview_dir.exists()
    assert manager.retire(PR_ID, "merged")["status"] == "removed"


def test_retire_of_an_already_removed_preview_touches_no_files(tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews")
    assert manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False).ok
    preview_dir = Path(store.preview_get("repo-key", PR_ID)["dir"])
    assert manager.retire(PR_ID, "merged")["status"] == "removed"

    # The sweep re-sees a merged PR on every pass. A row already removed is a no-op, not
    # a second delete of whatever was put back under the same path.
    preview_dir.mkdir(parents=True)
    sentinel = preview_dir / "work"
    sentinel.mkdir()
    (sentinel / "package.json").write_text("{}")
    again = manager.retire(PR_ID, "merged")
    assert again["status"] == "removed"
    assert (sentinel / "package.json").exists()


def test_second_build_of_the_same_preview_defers_without_clobbering_the_row(
        tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(concurrency=2), root=tmp_path / "previews")
    assert manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False).ok
    tip2 = repo.commit_push({"app.txt": "v2\n"})

    with manager._preview_lock(PR_ID) as acquired:
        assert acquired
        result = manager.build(PR_ID, tip=tip2, branch="pr/widget", announce=False)
    assert result.deferred and result.status == "pending"
    assert "already running" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "ready" and row["tip"] == repo.tip


def test_a_retire_during_a_build_leaves_the_build_running(tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="sleep 1 && mkdir -p dist && cp app.txt dist/index.html",
            timeout_s=20),
        root=tmp_path / "previews")
    results: list[previews.BuildResult] = []
    worker = threading.Thread(target=lambda: results.append(
        manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)))
    worker.start()
    preview_dir = manager.preview_dir(PR_ID)
    deadline = time.monotonic() + 10
    while not (preview_dir / "work").is_dir() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (preview_dir / "work").is_dir(), "the build never created its snapshot"

    assert manager.retire(PR_ID, "merged") is None
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert results and results[0].ok, results[0].error if results else "no result"
    assert (preview_dir / "out" / "index.html").read_text() == "v1\n"
    assert manager.retire(PR_ID, "merged")["status"] == "removed"


def test_second_build_defers_when_the_concurrency_slot_is_held(tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(concurrency=1), root=tmp_path / "previews")
    with manager._slot() as acquired:
        assert acquired
        result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert result.deferred and result.status == "pending"
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "pending" and row["url"] == ""
    # The lock is released, so the next attempt builds.
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert result.ok


def test_build_timeout_and_output_limits_are_enforced(tmp_path, repo, store):
    slow = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command="sleep 30", timeout_s=1),
        root=tmp_path / "previews")
    started = time.monotonic()
    result = slow.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert not result.ok and "timed out after 1s" in result.error
    assert time.monotonic() - started < 10

    big = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist && truncate -s 2M dist/big.bin && echo ok > dist/index.html",
            max_output_mb=1),
        root=tmp_path / "previews")
    result = big.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert not result.ok and "over 1 MB" in result.error
    assert not (Path(store.preview_get("repo-key", PR_ID)["dir"]) / "out").exists()


def test_missing_output_and_escaping_symlink_are_refused(tmp_path, repo, store):
    missing = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command="true"), root=tmp_path / "previews")
    result = missing.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert not result.ok and "output directory 'dist' does not exist" in result.error

    escaping = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist && ln -s /etc/passwd dist/passwd"),
        root=tmp_path / "previews")
    result = escaping.build(PR_ID, tip=repo.tip, branch="pr/widget")
    assert not result.ok and "symlink leaving the output directory" in result.error
    row = store.preview_get("repo-key", PR_ID)
    assert row["status"] == "failed" and row["url"] == ""


def test_build_log_is_bounded(tmp_path, repo, store):
    noisy = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(
            command="mkdir -p dist && echo ok > dist/index.html"
                    " && head -c 20000 /dev/zero | tr '\\0' x >&2",
            max_log_bytes=512),
        root=tmp_path / "previews")
    result = noisy.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    assert result.ok
    row = store.preview_get("repo-key", PR_ID)
    log_file = Path(row["dir"]) / "build.log"
    assert log_file.stat().st_size <= 512
    assert len(row["log_tail"]) <= 2000


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")
def test_bwrap_build_cannot_see_home_gateway_files_or_inherited_secrets(
        tmp_path, repo, store, monkeypatch):
    """The default sandbox hides the home tree and passes no inherited environment."""
    monkeypatch.setenv("HNG_TEST_SECRET", "do-not-leak")
    sentinel = tmp_path / "outside-secret.txt"
    sentinel.write_text("secret")
    home_sentinel = Path.home() / ".hermes" / "cache" / "scratch" / "hng-preview-sentinel"
    home_sentinel.parent.mkdir(parents=True, exist_ok=True)
    home_sentinel.write_text("home-secret")
    command = (
        "mkdir -p dist && echo page > dist/index.html"
        " && if [ -e " + str(sentinel) + " ]; then echo LEAK-TMP > dist/leak; fi"
        " && if [ -e " + str(home_sentinel) + " ]; then echo LEAK-HOME > dist/leak; fi"
        " && env | sort > dist/env.txt && printf '%s' \"${HNG_TEST_SECRET:-}\""
        " > dist/inherited.txt && printf '%s' \"${PUBLIC_FLAG:-}\" > dist/flag.txt"
    )
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(sandbox="bwrap", command=command,
                                   env=(("PUBLIC_FLAG", "yes"),)),
        root=tmp_path / "previews")
    try:
        result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
        assert result.ok, result.error
        out = Path(store.preview_get("repo-key", PR_ID)["dir"]) / "out"
        assert not (out / "leak").exists()
        assert (out / "inherited.txt").read_text() == ""
        assert (out / "flag.txt").read_text() == "yes"
        env_lines = (out / "env.txt").read_text().splitlines()
        assert not any(line.startswith("HNG_TEST_SECRET=") for line in env_lines)
        assert "PUBLIC_FLAG=yes" in env_lines
        assert "CI=true" in env_lines
        # No gateway state path exists inside the sandbox's mount namespace.
        assert not any("gateway.db" in line for line in env_lines)
    finally:
        try:
            home_sentinel.unlink()
        except OSError:
            pass


def test_sandbox_none_still_scrubs_environment(tmp_path, repo, store, monkeypatch):
    monkeypatch.setenv("HNG_TEST_SECRET", "do-not-leak")
    command = ("mkdir -p dist && echo page > dist/index.html"
               " && printf '%s' \"${HNG_TEST_SECRET:-}\" > dist/secret.txt"
               " && printf '%s' \"${PUBLIC_FLAG:-}\" > dist/flag.txt")
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(sandbox="none", command=command,
                                   env=(("PUBLIC_FLAG", "ok"),)),
        root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    assert result.ok, result.error
    out = Path(store.preview_get("repo-key", PR_ID)["dir"]) / "out"
    assert (out / "secret.txt").read_text() == ""
    assert (out / "flag.txt").read_text() == "ok"


def test_bwrap_argv_never_mounts_the_home_tree_or_its_ancestors(monkeypatch):
    home = Path.home()
    monkeypatch.setenv("PATH", f"/:{home}:{home}/Projects:{home}/.local/bin:/usr/bin:/bin")
    # Reading the argv needs no binary on this host: the build that runs it is skipped when
    # bwrap is missing (`test_bwrap_build_...`), and a CI runner may not install it. Stubbing
    # the lookup keeps this assertion about the argv, not about what the host has installed.
    real_which = shutil.which
    monkeypatch.setattr(previews.shutil, "which",
                        lambda name: "/usr/bin/bwrap" if name == "bwrap" else real_which(name))
    argv, _env = previews._sandbox_command(make_preview_config(sandbox="bwrap"),
                                           Path("/tmp/work"))
    binds = [(argv[index + 1], argv[index + 2])
             for index in range(len(argv) - 2) if argv[index] == "--ro-bind"]
    for source, _dest in binds:
        resolved = Path(source).resolve()
        assert resolved != Path("/") and resolved != home
        assert not home.is_relative_to(resolved), f"bound an ancestor of home: {source}"
    assert any("--tmpfs" == argv[index] and argv[index + 1] == "/home"
               for index in range(len(argv) - 1))
    assert "--clearenv" in argv


def test_bwrap_is_required_unless_explicitly_opted_out(tmp_path, tmp_path_factory,
                                                      repo, store, monkeypatch):
    monkeypatch.setattr(previews.shutil, "which", lambda name: None)
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(sandbox="bwrap"), root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    assert not result.ok and "bubblewrap" in result.error


# -- serving ------------------------------------------------------------------


def fetch(port: int, path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        body = response.read()
        return (response.status, {key.lower(): value for key, value in response.getheaders()},
                body)
    finally:
        connection.close()


async def serve(store: Store):
    server = PreviewServer(store, host="127.0.0.1", port=0)
    await server.start()
    return server, server.address[1]


@pytest.mark.asyncio
async def test_preview_server_serves_only_ready_previews_at_the_capability_path(
        tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews")
    built = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    assert built.ok
    row = store.preview_get("repo-key", PR_ID)
    prefix = f"/mastery/p/abababab/{row['token']}"
    server, port = await serve(store)
    try:
        status, headers, body = await asyncio.to_thread(fetch, port, prefix + "/")
        assert status == 200 and body == b"v1\n"
        assert headers["content-type"].startswith("text/html")
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["cache-control"] == "no-store"

        # Without the trailing slash the page redirects so relative assets resolve.
        status, headers, _body = await asyncio.to_thread(fetch, port, prefix)
        assert status == 302 and headers["location"] == prefix + "/"

        status, headers, body = await asyncio.to_thread(fetch, port, prefix + "/assets/app.js")
        assert status == 200 and headers["content-type"].startswith("text/javascript")
        assert body == b"built"

        # An SPA route with no file falls back to index.html; a missing asset is a 404.
        status, _headers, body = await asyncio.to_thread(fetch, port, prefix + "/route/deep")
        assert status == 200 and body == b"v1\n"
        status, _headers, _body = await asyncio.to_thread(fetch, port, prefix + "/missing.js")
        assert status == 404

        # A proxy that strips the public path still matches the relative path.
        stripped = f"/p/abababab/{row['token']}/"
        status, _headers, body = await asyncio.to_thread(fetch, port, stripped)
        assert status == 200 and body == b"v1\n"

        # Wrong token, a tip-in-the-path URL from before the stable shape, traversal: no
        # detail, no file.
        wrong = prefix.replace(row["token"], "x" * len(row["token"]))
        status, _headers, body = await asyncio.to_thread(fetch, port, wrong + "/")
        assert status == 404
        old_tip = f"/mastery/p/abababab/{repo.tip[:8]}/{row['token']}/"
        status, _headers, _body = await asyncio.to_thread(fetch, port, old_tip)
        assert status == 404
        status, _headers, _body = await asyncio.to_thread(
            fetch, port, prefix + "/%2e%2e/%2e%2e/secret.txt")
        assert status in (400, 404)

        # HEAD returns headers with no body; other methods are refused.
        status, headers, body = await asyncio.to_thread(fetch, port, prefix + "/", "HEAD")
        assert status == 200 and body == b"" and int(headers["content-length"]) == 3
        status, headers, _body = await asyncio.to_thread(fetch, port, prefix + "/", "POST")
        assert status == 405 and "allow" not in headers

        # A symlink inside the output that points outside is never served.
        out = Path(row["dir"]) / "out"
        secret = tmp_path / "outside.txt"
        secret.write_text("outside-secret")
        os.symlink(secret, out / "leak.txt")
        status, _headers, _body = await asyncio.to_thread(fetch, port, prefix + "/leak.txt")
        assert status == 404
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_rebuild_serves_the_new_build_at_the_same_url_and_failures_stop_serving(
        tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(command=BUILD_FAILS_ON_FAIL),
        root=tmp_path / "previews")
    manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    row = store.preview_get("repo-key", PR_ID)
    stable = f"/mastery/p/abababab/{row['token']}"
    server, port = await serve(store)
    try:
        status, _h, _b = await asyncio.to_thread(fetch, port, stable + "/")
        assert status == 200

        tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{}\n"})
        second = manager.build(PR_ID, tip=tip2, branch="pr/widget", announce=False)
        assert second.ok
        # The same stable URL now serves the new build; the old tip-in-path URL was never
        # a route under the stable shape.
        status, _h, body = await asyncio.to_thread(fetch, port, stable + "/")
        assert status == 200 and body == b"v2\n"
        old_shape = f"/mastery/p/abababab/{repo.tip[:8]}/{row['token']}/"
        status, _h, _b = await asyncio.to_thread(fetch, port, old_shape)
        assert status == 404

        failing = repo.commit_push({"app.txt": "fail\n"})
        failed = manager.build(PR_ID, tip=failing, branch="pr/widget", announce=False)
        assert not failed.ok
        status, _h, _b = await asyncio.to_thread(fetch, port, stable + "/")
        assert status == 404, "a failed rebuild takes the preview offline"
        manager.retire(PR_ID, "merged")
        status, _h, _b = await asyncio.to_thread(fetch, port, stable + "/")
        assert status == 404
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_access_none_omits_the_token_only_when_configured(tmp_path, repo, store):
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(access="none"), root=tmp_path / "previews")
    result = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", announce=False)
    assert result.ok
    assert result.url == f"{PUBLIC}/p/abababab/"
    server, port = await serve(store)
    try:
        status, _h, body = await asyncio.to_thread(
            fetch, port, "/mastery/p/abababab/")
        assert status == 200 and body == b"v1\n"
        status, _h, _b = await asyncio.to_thread(
            fetch, port, "/mastery/p/abababab/../")
        assert status in (400, 404)
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_merged_prs_link_404s_and_the_pr_comment_stays(tmp_path, repo, store):
    pr_comments = FakePrComments()
    manager = previews.PreviewManager(
        store=store, repo_key="repo-key", repo_path=repo.repo,
        config=make_preview_config(), root=tmp_path / "previews",
        pr_comment=pr_comments)
    built = manager.build(PR_ID, tip=repo.tip, branch="pr/widget", task_id=TASK_ID)
    assert built.ok and len(pr_comments.calls) == 1
    row = store.preview_get("repo-key", PR_ID)
    path = f"/mastery/p/abababab/{row['token']}/"
    server, port = await serve(store)
    try:
        status, _h, body = await asyncio.to_thread(fetch, port, path)
        assert status == 200 and body == b"v1\n"
        manager.retire(PR_ID, "merged")
        status, _h, _b = await asyncio.to_thread(fetch, port, path)
        assert status == 404, "a merged PR's link 404s"
        assert len(pr_comments.calls) == 1, "the PR comment stays"
        assert store.preview_get("repo-key", PR_ID)["pr_announced"] == row["url"]
    finally:
        await server.stop()


def test_safe_request_path_rejects_traversal_and_control_characters():
    assert safe_request_path("/a/b.js") == "/a/b.js"
    assert safe_request_path("/a/%2e%2e/b") is None
    assert safe_request_path("/a/%00/b") is None
    assert safe_request_path("http://preview.example/a") == "/a"
    assert safe_request_path("relative") is None


# -- lifecycle through the ngit pass -----------------------------------------


def _sync_previews(tmp_path: Path, home: Path, store: Store, repo: Repo,
                   pr_comment=None, **config_overrides):
    harness = Harness(home, store)
    harness.target = replace(harness.target, repo=repo.repo)
    manager = previews.PreviewManager(
        store=store, repo_key=harness.target.key, repo_path=repo.repo,
        config=make_preview_config(**config_overrides), root=tmp_path / "previews",
        board=harness.board, pr_comment=pr_comment, now=lambda: harness.now())
    harness.previews = manager
    return harness, manager


def test_sync_opens_reviews_and_previews_a_trusted_pr(tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo)
    pr = make_pr("a1", commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])

    report = harness.sync()

    row = store.preview_get(harness.target.key, pr.id)
    assert row is not None and row["status"] == "ready"
    assert row["url"] == f"{PUBLIC}/p/a1a1a1a1/{row['token']}/"
    assert report.previews["built"] == 1
    assert any("preview ready for PR a1a1a1a1" in note for note in report.notes)
    assert any(line.startswith("previews: 1 built") for line in report.lines())
    comments = harness.comments(row["task_id"])
    assert any(row["url"] in str(comment.get("body")) for comment in comments)
    assert (Path(row["dir"]) / "out" / "index.html").read_text() == "v1\n"

    # A poll with no news neither rebuilds nor comments again.
    harness.prs_data = ([], [])
    report = harness.sync()
    assert report.previews["built"] == 0
    assert len(harness.comments(row["task_id"])) == len(comments)


def test_sync_revision_rebuilds_and_merge_retires_the_preview(tmp_path, home, store, repo):
    pr_comments = FakePrComments()
    harness, _manager = _sync_previews(tmp_path, home, store, repo,
                                       pr_comment=pr_comments)
    pr = make_pr("a1", commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    first = store.preview_get(harness.target.key, pr.id)
    assert first["status"] == "ready"
    assert first["pr_announced"] == first["url"]
    assert len(pr_comments.calls) == 1
    assert pr_comments.calls[0][0] == pr.id and pr_comments.calls[0][2] == TRUSTED_HEX
    assert pr_comments.calls[0][1].startswith(f"preview ready: {first['url']}\n")

    tip2 = repo.commit_push({"app.txt": "v2\n", "asset.css": "body{color:red}\n"})
    revision = ngit_fold.Revision(pr_id=pr.id, event_id=event_id("b2"), commit=tip2,
                                  author=TRUSTED_HEX, created_at=2000)
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision])
    report = harness.sync()

    second = store.preview_get(harness.target.key, pr.id)
    assert second["status"] == "ready" and second["tip"] == tip2
    assert second["url"] == f"{PUBLIC}/p/a1a1a1a1/{second['token']}/"
    assert second["url"] == first["url"] and second["token"] == first["token"]
    assert (Path(second["dir"]) / "out" / "index.html").read_text() == "v2\n"
    assert report.previews["built"] == 1
    # The card comment stays per tip (both name the same stable URL); the PR comment is
    # one per PR because its URL did not change.
    assert sum(1 for line in harness.comments(second["task_id"])
               if second["url"] in str(line.get("body"))) == 2
    assert len(pr_comments.calls) == 1

    merge = ngit_fold.Merge(pr_id=pr.id, event_id=event_id("c3"),
                            commit="e" * 40, author=TRUSTED_HEX, created_at=3000)
    harness.prs_data = ngit_fold.PrFeed(merges=[merge])
    report = harness.sync()

    retired = store.preview_get(harness.target.key, pr.id)
    assert retired["status"] == "removed" and retired["reason"] == "merged"
    assert retired["url"] == ""
    assert not Path(retired["dir"]).exists()
    assert report.previews["removed"] == 1
    assert len(pr_comments.calls) == 1, "the PR comment stays; nothing retracts it"
    assert retired["pr_announced"] == first["url"]


def test_sync_close_retires_the_preview(tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo)
    pr = make_pr("a1", commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    assert store.preview_get(harness.target.key, pr.id)["status"] == "ready"

    closed = ngit_fold.Closed(pr_id=pr.id, event_id=event_id("d4"), author=TRUSTED_HEX,
                              created_at=4000)
    harness.prs_data = ngit_fold.PrFeed(closed=[closed])
    report = harness.sync()

    row = store.preview_get(harness.target.key, pr.id)
    assert row["status"] == "removed" and row["reason"] == "closed"
    assert report.previews["removed"] == 1


def test_sync_does_not_build_for_an_untrusted_pr_until_it_is_authorised(
        tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo)
    pr = make_pr("a1", author=STRANGER_HEX, commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])

    report = harness.sync()

    assert store.preview_get(harness.target.key, pr.id) is None
    assert report.previews["built"] == 0
    task = harness.board.review_task(pr.id)
    assert task is not None and task["status"] == "blocked"
    assert not any("Preview" in str(comment.get("body"))
                   for comment in harness.comments(task["id"]))

    # A trusted `review-required` label vouches for it; the next pass frees the card and
    # builds the preview, the same way `hng ngit answer --yes` does.
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="c" * 64, created_at=1000,
        relay="wss://relay.example", author=TRUSTED_HEX),)
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()
    row = store.preview_get(harness.target.key, pr.id)
    assert row is not None and row["status"] == "ready"
    assert report.previews["built"] == 1
    assert harness.board.task(task["id"])["status"] == "ready"
    detail = json.loads(store.ngit_link(harness.target.key, ngit_fold.KIND_PR, pr.id)["detail"])
    assert detail.get("authorised") is True


def test_ngit_answer_yes_authorises_a_preview(tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo)
    pr = make_pr("a1", author=STRANGER_HEX, commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    task = harness.board.review_task(pr.id)
    assert task is not None and task["status"] == "blocked"

    result = ngit.answer(store, harness.control, ref=str(task["id"]), yes=True,
                         by=TRUSTED_HEX, home=harness.home)

    assert result["changed"] is True
    link = store.ngit_link(harness.target.key, ngit_fold.KIND_PR, pr.id)
    assert link["state"] == "signalled"
    assert json.loads(link["detail"]).get("authorised") is True
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()
    assert report.previews["built"] == 1
    assert store.preview_get(harness.target.key, pr.id)["status"] == "ready"


def test_sync_records_a_failed_build_without_a_link_and_does_not_retry_it(
        tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo,
                                       command=BUILD_FAILS_ON_FAIL)
    failing_tip = repo.commit_push({"app.txt": "fail\n"})
    pr = make_pr("a1", commit=failing_tip, branch="pr/widget")
    harness.prs_data = ([pr], [])

    report = harness.sync()

    row = store.preview_get(harness.target.key, pr.id)
    assert row["status"] == "failed" and row["url"] == ""
    assert "exited 3" in row["error"]
    assert report.previews["failed"] == 1
    comments = [c for c in harness.comments(row["task_id"]) if "Preview" in str(c.get("body"))]
    assert len(comments) == 1 and "https://" not in str(comments[0]["body"])

    # The same failing tip is not attempted again on the next quiet pass.
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()
    assert report.previews["failed"] == 0 and report.previews["built"] == 0
    assert len([c for c in harness.comments(row["task_id"])
                if "Preview" in str(c.get("body"))]) == 1


def test_sync_dry_run_counts_a_preview_without_building_it(tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo)
    pr = make_pr("a1", commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])

    report = harness.sync(dry_run=True)

    assert report.previews["would_build"] == 1 and report.previews["built"] == 0
    assert store.preview_get(harness.target.key, pr.id) is None
    assert not (tmp_path / "previews").exists() or not any(
        (tmp_path / "previews").rglob("out"))
    assert any(line.startswith("previews: 0 built") for line in report.lines())


def test_sync_expires_a_preview_after_retention(tmp_path, home, store, repo):
    now = [1_000_000.0]
    harness = Harness(home, store, now=lambda: now[0])
    harness.target = replace(harness.target, repo=repo.repo)
    manager = previews.PreviewManager(
        store=store, repo_key=harness.target.key, repo_path=repo.repo,
        config=make_preview_config(retention_hours=1), root=tmp_path / "previews",
        board=harness.board, now=lambda: now[0])
    harness.previews = manager
    pr = make_pr("a1", commit=repo.tip, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    row = store.preview_get(harness.target.key, pr.id)
    assert row["status"] == "ready"

    now[0] += 3601
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()

    row = store.preview_get(harness.target.key, pr.id)
    assert row["status"] == "expired" and row["url"] == ""
    assert report.previews["expired"] == 1
    assert not Path(row["dir"]).exists()
    # Expiry does not trigger an immediate rebuild of the same tip.
    report = harness.sync()
    assert report.previews["built"] == 0
    assert store.preview_get(harness.target.key, pr.id)["status"] == "expired"


def test_sync_builds_at_most_builds_per_pass_and_defers_the_rest(tmp_path, home, store, repo):
    harness, _manager = _sync_previews(tmp_path, home, store, repo, builds_per_pass=1)
    first = make_pr("a1", commit=repo.tip, branch="pr/widget")
    second = make_pr("a2", commit=repo.tip, branch="pr/other",
                     subject="Another widget", created_at=1001)
    harness.prs_data = ([first, second], [])

    report = harness.sync()

    built = [pr.id for pr in (first, second)
             if (row := store.preview_get(harness.target.key, pr.id)) is not None
             and row["status"] == "ready"]
    assert len(built) == 1
    assert report.previews["built"] == 1 and report.previews["deferred"] == 1
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()
    assert report.previews["built"] == 1 and report.previews["deferred"] == 0


# -- CLI ----------------------------------------------------------------------


def _cli_config(tmp_path: Path, repo: Repo, command: str = BUILD_OK) -> tuple[str, Store]:
    cfg = {
        "store": str(tmp_path / "cli.db"),
        "ngit": {
            "previews_root": str(tmp_path / "cli-previews"),
            "repositories": [
                {"name": "mastery", "path": str(repo.repo), "board": BOARD},
            ],
            "previews": {
                "mastery": {
                    "build": {"command": command, "output": "dist"},
                    "public_url": PUBLIC,
                    "sandbox": "none",
                    "timeout_s": 20,
                },
            },
        },
    }
    path = tmp_path / "preview-config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    store = Store(tmp_path / "cli.db")
    pr_id = event_id("f1")
    store.ngit_link_save(
        str(repo.repo), ngit_fold.KIND_PR, pr_id, state="signalled", board=BOARD,
        detail={"nevent": "", "subject": "CLI preview", "author": TRUSTED_HEX,
                "branch": "pr/widget", "commit": repo.tip, "tip": repo.tip})
    store.close()
    return str(path), Store(tmp_path / "cli.db")


def test_cli_preview_build_inspect_clean_and_list(tmp_path, repo, capsys):
    path, store = _cli_config(tmp_path, repo)
    store.close()
    pr_id = event_id("f1")
    short = pr_id[:8]

    assert cli.main(["--config", path, "preview", "build", short,
                     "--repository", "mastery", "--no-announce"]) == 0
    out = capsys.readouterr().out
    assert "preview ready: https://preview.example/mastery/p/" in out

    store = Store(tmp_path / "cli.db")
    row = store.preview_get(str(repo.repo), pr_id)
    store.close()
    assert row["status"] == "ready" and row["url"]
    assert (Path(row["dir"]) / "out" / "index.html").read_text() == "v1\n"

    assert cli.main(["--config", path, "preview", "inspect", short,
                     "--repository", "mastery"]) == 0
    inspected = capsys.readouterr().out
    assert "ready" in inspected and row["url"] in inspected
    assert repo.tip[:12] in inspected

    assert cli.main(["--config", path, "preview", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["pr_id"] for item in listed] == [pr_id]

    assert cli.main(["--config", path, "preview", "clean", short,
                     "--repository", "mastery"]) == 0
    assert "preview cleaned" in capsys.readouterr().out
    assert not Path(row["dir"]).exists()
    store = Store(tmp_path / "cli.db")
    row = store.preview_get(str(repo.repo), pr_id)
    store.close()
    assert row["status"] == "removed" and row["url"] == ""

    assert cli.main(["--config", path, "preview", "inspect", short,
                     "--repository", "mastery"]) == 0
    inspected = capsys.readouterr().out
    assert "removed" in inspected and "(not served while removed)" in inspected


def test_cli_preview_build_failure_exits_nonzero_with_the_log(tmp_path, repo, capsys):
    failing_tip = repo.commit_push({"app.txt": "fail\n"})
    path, store = _cli_config(tmp_path, repo, command=BUILD_FAILS_ON_FAIL)
    pr_id = event_id("f1")
    row = store.ngit_link(str(repo.repo), ngit_fold.KIND_PR, pr_id)
    detail = json.loads(row["detail"])
    detail["commit"] = detail["tip"] = failing_tip
    store.ngit_link_save(str(repo.repo), ngit_fold.KIND_PR, pr_id, state="signalled",
                         detail=detail)
    store.close()

    code = cli.main(["--config", path, "preview", "build", pr_id[:8],
                     "--repository", "mastery", "--no-announce"])

    captured = capsys.readouterr()
    assert code == 1
    assert "preview build failed" in captured.err
    assert "boom from build" in captured.err
    store = Store(tmp_path / "cli.db")
    row = store.preview_get(str(repo.repo), pr_id)
    store.close()
    assert row["status"] == "failed" and row["url"] == ""


def test_cli_preview_refuses_a_repo_with_no_preview_config(tmp_path, repo, capsys):
    cfg = {
        "store": str(tmp_path / "none.db"),
        "ngit": {"repositories": [
            {"name": "mastery", "path": str(repo.repo), "board": BOARD}]},
    }
    path = tmp_path / "no-previews.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    code = cli.main(["--config", str(path), "preview", "build", "abcd1234",
                     "--repository", "mastery"])
    assert code == 2
    assert "ngit.previews" in capsys.readouterr().err


def test_cli_preview_serve_rejects_a_malformed_listen_address(tmp_path, capsys):
    cfg = {"store": str(tmp_path / "s.db"), "ngit": {"previews_listen": "127.0.0.1"}}
    path = tmp_path / "serve.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert cli.main(["--config", str(path), "preview", "serve"]) == 2
    assert "host:port" in capsys.readouterr().err
