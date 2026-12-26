"""Integration tests for every execute_tool dispatcher branch.

These tests exercise the MCP tool branches end-to-end against a real
local bare git repository (``file://`` protocol). No network is touched.
This is the coverage lift recommended in the validation report: primitive
tests in test_optimizations.py prove the building blocks work; these tests
prove the dispatcher wires them up correctly.

Fixture shape:

    tmp_path/
      bare.git/               <-- the "remote" Overleaf repo
      overleaf_cache/
        test-project/          <-- the local clone the server reads/writes
      overleaf_config.json    <-- redirects the server to this test setup

The ``OVERLEAF_GIT_URL`` env var points at ``file://{tmp_path}/bare.git``
so ``ensure_repo`` can clone/pull/push against it exactly like the real
Overleaf endpoint, but in process with no auth.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from git import Git, GitCommandError, HookExecutionError, IndexFile, Remote, Repo

from overleaf_mcp import config as config_mod
from overleaf_mcp import git_ops, tools
from overleaf_mcp.latex import parse_sections
from overleaf_mcp.tools import execute_tool


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_module_state():
    """Prevent cache/lock leakage between tests."""
    config_mod._CONFIG_CACHE = None
    git_ops._LAST_PULL.clear()
    git_ops._PROJECT_RWLOCKS.clear()
    yield
    config_mod._CONFIG_CACHE = None
    git_ops._LAST_PULL.clear()
    git_ops._PROJECT_RWLOCKS.clear()


PROJECT_ID = "test-project"


@pytest.fixture
def bare_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Repo]:
    """Set up a local bare repo with an initial commit + config redirect.

    The server's ``_build_git_url`` appends ``/{project_id}`` to
    ``OVERLEAF_GIT_URL``, so we place the bare repo at ``{tmp_path}/{PROJECT_ID}``
    and point the server at ``file://{tmp_path}``. ``ensure_repo`` then clones
    via the normal code path, no monkeypatching of git ops required.

    Returns ``(tmp_path, bare_repo)``.
    """
    # Bare "remote" lives at tmp_path/test-project so that
    # OVERLEAF_GIT_URL=file://{tmp_path} + project_id=test-project
    # resolves to file://{tmp_path}/test-project.
    bare_path = tmp_path / PROJECT_ID
    bare = Repo.init(bare_path, bare=True)

    # Seed with an initial commit by cloning, committing, pushing back
    seed_path = tmp_path / "_seed"
    seed = Repo.clone_from(str(bare_path), seed_path)
    with seed.config_writer() as cfg:
        cfg.set_value("user", "name", "Test Seeder")
        cfg.set_value("user", "email", "seed@test.local")
    (seed_path / "main.tex").write_text(
        r"""\documentclass{article}
\begin{document}
\section{Introduction}
Hello world.

\section{Methods}
We did things.
\end{document}
"""
    )
    (seed_path / "refs.bib").write_text("@book{foo, title={Foo}, author={Bar}}\n")
    seed.index.add(["main.tex", "refs.bib"])
    seed.index.commit("initial commit")
    seed.remotes.origin.push()

    # Make the bare repo's HEAD match the seeded branch (default may be
    # main or master depending on the host's git config).
    default_branch = seed.active_branch.name
    with bare.config_writer() as cfg:
        cfg.set_value("HEAD", "ref", f"refs/heads/{default_branch}")

    # Point the server at this setup. The cache dir is a sibling of the
    # bare repo so rglob-based file listers don't walk it.
    cache_dir = tmp_path / "overleaf_cache"
    # NB: git_ops.TEMP_DIR is a local reference imported from config, so we
    # patch it on git_ops (where get_repo_path reads it), not on config.
    monkeypatch.setattr(git_ops, "TEMP_DIR", str(cache_dir))
    monkeypatch.setattr(git_ops, "OVERLEAF_GIT_URL", f"file://{tmp_path}")

    # Write a matching config so resolve_project() can find the project
    config_path = tmp_path / "overleaf_config.json"
    config_path.write_text(
        json.dumps(
            {
                "projects": {
                    "test-project": {
                        "name": "Test Project",
                        "projectId": PROJECT_ID,
                        "gitToken": "dummy-token-unused-with-file-url",
                    }
                },
                "defaultProject": "test-project",
            }
        )
    )
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(config_path))

    # Configure git identity on the working clone so commits succeed in CI
    # where no global user.name/user.email is set.
    monkeypatch.setenv("OVERLEAF_GIT_AUTHOR_NAME", "Overleaf MCP Test")
    monkeypatch.setenv("OVERLEAF_GIT_AUTHOR_EMAIL", "test@overleaf.local")

    return tmp_path, bare


def run(name: str, args: dict) -> str:
    """Shorthand: invoke a dispatcher branch synchronously."""
    return asyncio.run(execute_tool(name, args))


# ---------------------------------------------------------------------------
# CREATE branches
# ---------------------------------------------------------------------------


def test_create_project_returns_snip_url():
    """create_project builds a data: URL for the browser — no git touch."""
    result = run(
        "create_project", {"content": r"\documentclass{article}\begin{document}X\end{document}"}
    )
    assert "open this URL in your browser" in result
    assert "overleaf.com/docs" in result


def test_create_file_writes_and_commits(bare_repo):
    tmp_path, bare = bare_repo
    result = run("create_file", {"file_path": "appendix.tex", "content": "Hello"})
    assert "Created and pushed" in result
    # Verify it landed on the bare remote
    log = bare.git.log("--oneline")
    assert "Add appendix.tex" in log


def test_create_file_rejects_existing(bare_repo):
    result = run("create_file", {"file_path": "main.tex", "content": "dup"})
    assert "already exists" in result


def test_create_file_dry_run_leaves_tree_clean(bare_repo):
    tmp_path, bare = bare_repo
    result = run("create_file", {"file_path": "ghost.tex", "content": "X", "dry_run": True})
    assert "Dry run" in result
    assert "No changes were written" in result
    # File must not exist on disk
    assert not (tmp_path / "overleaf_cache" / PROJECT_ID / "ghost.tex").exists()


def test_create_file_no_push(bare_repo):
    """push=False should commit locally but not push to the remote."""
    tmp_path, bare = bare_repo
    result = run("create_file", {"file_path": "local.tex", "content": "X", "push": False})
    assert "Created '" in result  # no "and pushed"
    assert "pushed" not in result
    # Bare remote should NOT have the new file
    log = bare.git.log("--oneline")
    assert "Add local.tex" not in log


# ---------------------------------------------------------------------------
# READ branches
# ---------------------------------------------------------------------------


def test_list_projects_empty_when_no_config(tmp_path, monkeypatch):
    """If neither config file nor env vars are set, list_projects returns help."""
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(tmp_path / "nonexistent.json"))
    monkeypatch.delenv("OVERLEAF_PROJECT_ID", raising=False)
    monkeypatch.delenv("OVERLEAF_GIT_TOKEN", raising=False)
    result = run("list_projects", {})
    assert "No projects configured" in result


def test_list_projects_with_config(bare_repo):
    result = run("list_projects", {})
    assert "test-project" in result
    assert "(default)" in result


def test_list_files_all(bare_repo):
    result = run("list_files", {})
    assert "main.tex" in result
    assert "refs.bib" in result


def test_list_files_filtered_by_extension(bare_repo):
    result = run("list_files", {"extension": ".bib"})
    assert "refs.bib" in result
    assert "main.tex" not in result


def test_list_files_no_match(bare_repo):
    result = run("list_files", {"extension": ".xyz"})
    assert "No files found" in result


def test_read_file_success(bare_repo):
    result = run("read_file", {"file_path": "main.tex"})
    assert r"\documentclass{article}" in result
    assert "\\section{Introduction}" in result


def test_read_file_not_found(bare_repo):
    result = run("read_file", {"file_path": "does_not_exist.tex"})
    assert "not found" in result


def test_read_file_rejects_path_traversal(bare_repo):
    """validate_path must block paths escaping the repo root."""
    with pytest.raises(ValueError, match="escapes repository root"):
        run("read_file", {"file_path": "../../etc/passwd"})
    # A sibling clone whose name extends this one passes a plain prefix check.
    with pytest.raises(ValueError, match="escapes repository root"):
        run("read_file", {"file_path": f"../{PROJECT_ID}-other/main.tex"})


@pytest.mark.parametrize("path", [".git/config", ".GIT/config", "sub/../.git/config"])
def test_git_metadata_is_unreachable(bare_repo, path):
    """.git/config holds the token and can run commands: no reads, no writes."""
    tmp_path, _ = bare_repo
    run("list_files", {})
    config = tmp_path / "overleaf_cache" / PROJECT_ID / ".git" / "config"
    with pytest.raises(ValueError, match="inside Git metadata"):
        run("read_file", {"file_path": path})
    with pytest.raises(ValueError, match="inside Git metadata"):
        run("rewrite_file", {"file_path": path, "content": "pwned"})
    assert "pwned" not in config.read_text()


@pytest.mark.parametrize("tool", ["read_file", "rewrite_file", "sync_project"])
@pytest.mark.parametrize("absolute", [True, False])
def test_project_id_cannot_reach_other_repos(bare_repo, tool, absolute):
    """A path as project_id opened that repo and rewrote its origin URL."""
    tmp_path, _ = bare_repo
    run("list_files", {})  # the cache must exist for '../' to resolve
    other = Repo(tmp_path / "_seed")
    origin = other.remotes.origin.url
    args = {"project_id": str(tmp_path / "_seed") if absolute else "../_seed", "git_token": "t"}
    if tool != "sync_project":
        args["file_path"] = "main.tex"
    if tool == "rewrite_file":
        args["content"] = "pwned"
    with pytest.raises(ValueError, match="Invalid project ID"):
        run(tool, args)
    assert other.remotes.origin.url == origin
    assert not other.is_dirty()


def test_writes_are_utf8_with_lf_on_every_platform(bare_repo):
    """Meaningful on Windows, whose defaults are a legacy code page and CRLF."""
    _, bare = bare_repo
    first, last = "\\section{Résumé}\nα ≈ β\n", "\\section{Résumé}\nα ≈ γ\n"
    run("create_file", {"file_path": "u.tex", "content": first})
    run("edit_file", {"file_path": "u.tex", "old_string": "β", "new_string": "γ"})
    assert bare.head.commit.tree["u.tex"].data_stream.read() == last.encode("utf-8")
    assert "α ≈ γ" in run("read_file", {"file_path": "u.tex"})


def test_get_diff_rejects_options_as_refs(bare_repo):
    """--output= would let a read-only tool write any file."""
    target = bare_repo[0] / "injected.txt"
    for args in ({"from_ref": f"--output={target}"}, {"to_ref": f"--output={target}"}):
        assert "must be Git references" in run("get_diff", args)
    assert not target.exists()


def test_files_listed_when_cache_is_under_a_dot_directory(bare_repo, monkeypatch):
    """The MCPB bundle's default cache is ~/.overleaf_mcp/cache."""
    monkeypatch.setattr(git_ops, "TEMP_DIR", str(bare_repo[0] / ".hidden" / "cache"))
    listing = run("list_files", {})
    assert "main.tex" in listing
    assert ".git" not in listing
    assert "Files: 2 total, 1 .tex" in run("status_summary", {})


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_file", {"file_path": "new.tex", "content": "X"}),
        ("edit_file", {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}),
        ("rewrite_file", {"file_path": "main.tex", "content": "X"}),
        (
            "update_section",
            {"file_path": "main.tex", "section_title": "Methods", "new_content": "X"},
        ),
        ("delete_file", {"file_path": "refs.bib"}),
        (
            "edit_files",
            {
                "edits": [
                    {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"},
                    {"file_path": "refs.bib", "old_string": "Foo", "new_string": "Baz"},
                ]
            },
        ),
    ],
)
def test_rejected_push_is_reported_and_undone(bare_repo, tool, args):
    """GitPython does not raise on a rejected push; the tool must still say so."""
    tmp_path, bare = bare_repo
    head = bare.head.commit.hexsha
    hook = Path(bare.git_dir) / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    result = run(tool, args)
    assert result.startswith("Error: Overleaf rejected the push")
    assert "and pushed" not in result
    assert bare.head.commit.hexsha == head
    clone = Repo(tmp_path / "overleaf_cache" / PROJECT_ID)
    assert clone.head.commit.hexsha == head
    assert not clone.is_dirty(untracked_files=True)


def _before_push(monkeypatch, action):
    """Run *action* once, between the tool's commit and its push."""
    real_push, pending = tools._push, [action]

    async def push(*args):
        if pending:
            pending.pop()()
        return await real_push(*args)

    monkeypatch.setattr(tools, "_push", push)


def test_colliding_edit_can_be_retried(bare_repo, monkeypatch):
    """Someone edits on Overleaf between our pull and push."""
    tmp_path, bare = bare_repo
    clone = tmp_path / "overleaf_cache" / PROJECT_ID
    run("list_files", {})
    (clone / "refs.bib").write_text("uncommitted local work")

    def web_edit():
        seed = Repo(tmp_path / "_seed")
        (tmp_path / "_seed" / "web.tex").write_text("from the web editor")
        seed.index.add(["web.tex"])
        seed.index.commit("web edit")
        seed.remotes.origin.push().raise_if_error()

    _before_push(monkeypatch, web_edit)
    edit = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
    assert run("edit_file", edit).startswith("Error: Overleaf rejected the push")
    assert "Hello" in (clone / "main.tex").read_text()
    assert Repo(clone).git.show("stash@{0}:refs.bib") == "uncommitted local work"
    # The next read must refresh even though the last pull is within the TTL.
    assert "from the web editor" in run("read_file", {"file_path": "web.tex"})
    assert "Edited and pushed" in run("edit_file", edit)
    assert [c.message for c in bare.iter_commits()] == [
        "Edit main.tex",
        "web edit",
        "initial commit",
    ]


def test_unreachable_overleaf_keeps_commit_for_next_push(bare_repo, monkeypatch):
    """Nobody refused the edit, so it must not be thrown away."""
    tmp_path, bare = bare_repo
    remote, away = tmp_path / PROJECT_ID, tmp_path / "away"
    _before_push(monkeypatch, lambda: remote.rename(away))
    result = run("create_file", {"file_path": "a.tex", "content": "A"})
    assert result.startswith("Error: committed locally")
    away.rename(remote)
    assert "Created and pushed" in run("create_file", {"file_path": "b.tex", "content": "B"})
    assert {"a.tex", "b.tex"} <= {b.path for b in bare.head.commit.tree}


def _cloned(tmp_path: Path) -> Repo:
    run("list_files", {})
    return Repo(tmp_path / "overleaf_cache" / PROJECT_ID)


def _fail_git(monkeypatch, *command: str) -> None:
    """Make one Git command fail, for example ``stash pop``."""
    real_process = Git._call_process

    def process(self, method, *args, **kwargs):
        if (method, *args)[: len(command)] == command:
            raise GitCommandError(command, 128, b"index.lock: File exists")
        return real_process(self, method, *args, **kwargs)

    monkeypatch.setattr(Git, "_call_process", process)


def _collaborator_edits(tmp_path: Path, file_name: str, text: str) -> None:
    """Commit and push a change to the bare repo from the seed clone."""
    seed = Repo(tmp_path / "_seed")
    (tmp_path / "_seed" / file_name).write_text(text, newline="\n")
    seed.index.add([file_name])
    seed.index.commit("collaborator edit")
    seed.remotes.origin.push().raise_if_error()


def test_unpushed_commit_is_replayed_onto_collaborator_edit(bare_repo):
    """Unpushed work plus a remote edit used to fail every later pull and push."""
    tmp_path, bare = bare_repo
    run("rewrite_file", {"file_path": "main.tex", "content": "mine\n", "push": False})
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()

    result = run("read_file", {"file_path": "refs.bib"})
    assert "theirs" in result
    assert "could not refresh" not in result

    assert run("create_file", {"file_path": "new.tex", "content": "x"}).startswith("Created and")
    assert bare.git.show("HEAD:main.tex") == "mine"
    assert bare.git.show("HEAD:refs.bib") == "theirs"


def test_conflicting_unpushed_commit_is_set_aside(bare_repo):
    """A real conflict must keep both versions and leave the clone usable."""
    tmp_path, bare = bare_repo
    run("rewrite_file", {"file_path": "main.tex", "content": "mine\n", "push": False})
    _collaborator_edits(tmp_path, "main.tex", "theirs\n")
    git_ops._LAST_PULL.clear()

    result = run("read_file", {"file_path": "main.tex"})
    assert "theirs" in result
    assert "<<<<<<<" not in result
    clone = Repo(tmp_path / "overleaf_cache" / PROJECT_ID)
    [saved] = [h for h in clone.heads if h.name.startswith("overleaf-mcp-unpushed-")]
    assert saved.name in result
    assert clone.git.show(f"{saved.name}:main.tex") == "mine"
    assert "+mine" in run("get_diff", {"from_ref": "HEAD", "to_ref": saved.name})

    assert "Synced project" in run("sync_project", {})
    edit = {"file_path": "main.tex", "old_string": "theirs", "new_string": "merged"}
    assert run("edit_file", edit).startswith("Edited and pushed")
    assert bare.git.show("HEAD:main.tex") == "merged"


def test_uncommitted_work_survives_divergence(bare_repo):
    """Uncommitted and unpushed changes are both set aside, and both recoverable."""
    tmp_path, _ = bare_repo
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    run("rewrite_file", {"file_path": "main.tex", "content": "mine\n", "push": False})
    (clone_path / "main.tex").write_text("uncommitted\n")
    _collaborator_edits(tmp_path, "main.tex", "theirs\n")
    git_ops._LAST_PULL.clear()

    result = run("read_file", {"file_path": "main.tex"})
    assert "theirs" in result
    assert "overleaf-mcp-unpushed-" in result
    assert "git stash" in result
    clone = Repo(clone_path)
    assert clone.git.show("stash@{0}:main.tex") == "uncommitted"
    unpushed = next(h for h in clone.heads if h.name.startswith("overleaf-mcp-unpushed-"))
    assert clone.git.show(f"{unpushed.name}:main.tex") == "mine"


def _diverge(tmp_path: Path, remote_file: str) -> Repo:
    """Leave an unpushed edit of main.tex, and edit *remote_file* on Overleaf."""
    run("rewrite_file", {"file_path": "main.tex", "content": "mine\n", "push": False})
    _collaborator_edits(tmp_path, remote_file, "theirs\n")
    git_ops._LAST_PULL.clear()
    return Repo(tmp_path / "overleaf_cache" / PROJECT_ID)


def test_timed_out_fetch_leaves_unpushed_commits_alone(bare_repo, monkeypatch):
    """The abandoned fetch finishes after the lock is released; it must not replay."""
    tmp_path, _ = bare_repo
    clone = _diverge(tmp_path, "main.tex")
    mine = clone.head.commit.hexsha
    real_fetch, finished = Remote.fetch, threading.Event()

    def slow_fetch(self, *args, **kwargs):
        time.sleep(0.6)
        try:
            return real_fetch(self, *args, **kwargs)
        finally:
            finished.set()

    async def read_then_wait() -> str:
        result = await execute_tool("read_file", {"file_path": "main.tex"})
        await asyncio.to_thread(finished.wait, 10)
        await asyncio.sleep(0.5)  # time for a replay to start, if there is one
        return result

    with monkeypatch.context() as patched:
        patched.setattr(Remote, "fetch", slow_fetch)
        patched.setenv("OVERLEAF_GIT_TIMEOUT", "0.2")
        assert "timed out" in asyncio.run(read_then_wait())
    assert finished.is_set()
    assert clone.head.commit.hexsha == mine
    assert len(clone.heads) == 1

    # The next call replays under the lock, and says what it did.
    assert "overleaf-mcp-unpushed-" in run("read_file", {"file_path": "main.tex"})


def test_failed_replay_without_conflict_keeps_commits(bare_repo):
    tmp_path, bare = bare_repo
    clone = _diverge(tmp_path, "refs.bib")
    hook = Path(clone.git_dir) / "hooks" / "prepare-commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-says-no >&2\nexit 1\n")
    hook.chmod(0o755)

    result = run("read_file", {"file_path": "main.tex"})
    assert "mine" in result
    assert "unpushed local commits conflict" not in result
    assert "could not refresh" in result
    assert len(clone.heads) == 1

    hook.unlink()
    assert run("push_pending", {}).startswith("Pushed 1 commit(s):")
    assert bare.git.show("HEAD:main.tex") == "mine"


@pytest.mark.parametrize("tool", ["push_pending", "sync_project"])
def test_interrupted_replay_is_recovered(bare_repo, tool):
    """A server killed mid-rebase leaves a detached HEAD that every pull fails on."""
    tmp_path, _ = bare_repo
    clone = _diverge(tmp_path, "main.tex")
    clone.remotes.origin.fetch()
    with pytest.raises(GitCommandError):
        clone.git.rebase("@{upstream}")
    assert clone.head.is_detached

    assert "overleaf-mcp-unpushed-" in run(tool, {})
    assert not clone.head.is_detached
    assert "Synced project" in run("sync_project", {})


def test_damaged_replay_state_still_serves_the_snapshot(bare_repo):
    """If the interrupted rebase can't even be aborted, reads must keep working."""
    tmp_path, _ = bare_repo
    clone = _diverge(tmp_path, "main.tex")
    (Path(clone.git_dir) / "rebase-merge").mkdir()

    result = run("read_file", {"file_path": "main.tex"})
    assert "mine" in result
    assert "could not refresh" in result
    assert run("sync_project", {}).startswith("Error syncing:")


@pytest.mark.parametrize("spelling", ["Main.tex", "./MAIN.tex"])
def test_wrong_letter_case_is_refused(bare_repo, spelling):
    """macOS and Windows open it anyway, and Git would then track a second file."""
    tmp_path, bare = bare_repo
    run("list_files", {})
    if not (tmp_path / "overleaf_cache" / PROJECT_ID / "MAIN.TEX").exists():
        pytest.skip("case-sensitive file system")
    edits = [_edit("main.tex", "Hello", "Bye"), _edit(spelling, "We did", "They did")]
    with pytest.raises(ValueError, match="'main.tex'"):
        run("edit_files", {"edits": edits})
    with pytest.raises(ValueError, match="'main.tex'"):
        run("rewrite_file", {"file_path": spelling, "content": "x"})
    assert not Repo(tmp_path / "overleaf_cache" / PROJECT_ID).is_dirty()
    assert len(list(bare.iter_commits())) == 1


def test_token_is_sent_on_first_request():
    """Without this, git spends an extra round trip on a 401 per pull and push."""
    url = "https://git:tok@git.overleaf.com/abc"
    assert Git().config("--get-urlmatch", "http.proactiveAuth", url) == "basic"


def test_get_sections_finds_sections(bare_repo):
    result = run("get_sections", {"file_path": "main.tex"})
    assert "[section] Introduction" in result
    assert "[section] Methods" in result


def test_get_sections_no_sections(bare_repo):
    """A file with no \\section macros returns a clean 'no sections' message."""
    # First create a section-less file
    run("create_file", {"file_path": "plain.tex", "content": "no sections here"})
    result = run("get_sections", {"file_path": "plain.tex"})
    assert "No sections found" in result


def test_get_section_content_success(bare_repo):
    result = run("get_section_content", {"file_path": "main.tex", "section_title": "Methods"})
    assert "We did things" in result


def test_get_section_content_not_found(bare_repo):
    result = run(
        "get_section_content",
        {"file_path": "main.tex", "section_title": "Nonexistent"},
    )
    assert "not found" in result
    assert "Available sections" in result


def test_list_history_returns_commits(bare_repo):
    result = run("list_history", {"limit": 5})
    assert "Commit history" in result
    assert "initial commit" in result


def test_list_history_respects_limit_cap(bare_repo):
    """limit > 200 must be capped at 200."""
    result = run("list_history", {"limit": 500})
    # We only have 1 commit, so just verify no error + the cap-aware message
    assert "Commit history" in result
    assert "/200)" in result  # limit was clamped to 200
    assert "(showing 1/1)" in run("list_history", {"limit": -1})  # Git reads -1 as "all"


def test_get_diff_no_differences(bare_repo):
    """Diff HEAD against HEAD yields no output."""
    result = run("get_diff", {"from_ref": "HEAD", "to_ref": "HEAD"})
    assert "No differences found" in result


def test_get_diff_after_edit(bare_repo):
    """After an edit_file, a HEAD~1..HEAD diff shows the change."""
    run(
        "edit_file",
        {"file_path": "main.tex", "old_string": "Hello world.", "new_string": "Goodbye."},
    )
    result = run("get_diff", {"from_ref": "HEAD~1", "to_ref": "HEAD"})
    assert "-Hello world." in result
    assert "+Goodbye." in result


def test_get_diff_stat_mode(bare_repo):
    """stat mode returns compact per-file change counts, no patch body."""
    run(
        "edit_file",
        {"file_path": "main.tex", "old_string": "Hello world.", "new_string": "Goodbye."},
    )
    result = run("get_diff", {"from_ref": "HEAD~1", "to_ref": "HEAD", "mode": "stat"})
    assert "Diff (stat):" in result
    assert "main.tex" in result
    # git --stat output contains a '|' separator between filename and +/- bars
    assert "|" in result
    # Critical: the actual patch content must be absent
    assert "-Hello world." not in result
    assert "+Goodbye." not in result


def test_get_diff_name_only_mode(bare_repo):
    """name-only mode returns just the list of changed paths."""
    run(
        "edit_file",
        {"file_path": "main.tex", "old_string": "Hello world.", "new_string": "Goodbye."},
    )
    result = run("get_diff", {"from_ref": "HEAD~1", "to_ref": "HEAD", "mode": "name-only"})
    assert "Changed files:" in result
    assert "main.tex" in result
    # No patch content, no stat bars
    assert "-Hello world." not in result
    assert "|" not in result.split("Changed files:")[1]  # no stat bars after header


def test_get_diff_rejects_unknown_mode(bare_repo):
    """Unknown mode returns an error, not a git invocation."""
    result = run("get_diff", {"mode": "patchouli"})
    assert "unknown diff mode" in result
    assert "'unified', 'stat', 'name-only'" in result


def test_status_summary_detects_main_tex(bare_repo):
    result = run("status_summary", {})
    assert "Test Project" in result
    assert "main.tex" in result
    assert "[section] Introduction" in result


# ---------------------------------------------------------------------------
# UPDATE branches
# ---------------------------------------------------------------------------


def test_edit_file_replaces_unique_match(bare_repo):
    tmp_path, bare = bare_repo
    result = run(
        "edit_file",
        {"file_path": "main.tex", "old_string": "Hello world.", "new_string": "Hola."},
    )
    assert "Edited and pushed" in result
    # Verify content on the local clone
    content = (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").read_text()
    assert "Hola." in content
    assert "Hello world." not in content


def test_edit_file_rejects_missing_old_string(bare_repo):
    result = run(
        "edit_file",
        {"file_path": "main.tex", "old_string": "NONEXISTENT", "new_string": "X"},
    )
    assert "old_string not found" in result
    assert "File preview:" in result


def test_edit_file_rejects_ambiguous_match(bare_repo):
    """old_string appearing more than once must be rejected for safety."""
    # Add a file with duplicate content
    run(
        "create_file",
        {"file_path": "dup.tex", "content": "X\nX\nX"},
    )
    result = run(
        "edit_file",
        {"file_path": "dup.tex", "old_string": "X", "new_string": "Y"},
    )
    assert "appears more than once" in result
    assert "more specific" in result


def test_edit_file_dry_run(bare_repo):
    tmp_path, bare = bare_repo
    result = run(
        "edit_file",
        {
            "file_path": "main.tex",
            "old_string": "Hello world.",
            "new_string": "CHANGED",
            "dry_run": True,
        },
    )
    assert "Dry run" in result
    # Verify original content still on disk
    content = (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").read_text()
    assert "Hello world." in content


def test_rewrite_file_replaces_entire_content(bare_repo):
    tmp_path, bare = bare_repo
    new = r"\documentclass{report}\begin{document}new\end{document}"
    result = run(
        "rewrite_file",
        {"file_path": "main.tex", "content": new},
    )
    assert "Rewrote and pushed" in result
    content = (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").read_text()
    assert content == new


def test_rewrite_file_rejects_missing(bare_repo):
    result = run(
        "rewrite_file",
        {"file_path": "does_not_exist.tex", "content": "X"},
    )
    assert "not found" in result
    assert "Use create_file" in result


def test_update_section_replaces_body(bare_repo):
    tmp_path, bare = bare_repo
    result = run(
        "update_section",
        {
            "file_path": "main.tex",
            "section_title": "Methods",
            "new_content": "We used NLSQ warm-start with NUTS.",
        },
    )
    assert "Updated section 'Methods'" in result
    content = (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").read_text()
    assert "NLSQ warm-start" in content
    # Introduction must be untouched
    assert "Hello world." in content


def test_update_section_rejects_missing(bare_repo):
    result = run(
        "update_section",
        {
            "file_path": "main.tex",
            "section_title": "Nonexistent",
            "new_content": "X",
        },
    )
    assert "not found" in result


def _edit(file_path: str, old: str, new: str) -> dict[str, str]:
    return {"file_path": file_path, "old_string": old, "new_string": new}


def test_edit_files_makes_one_commit(bare_repo):
    _, bare = bare_repo
    edits = [
        _edit("main.tex", "Hello world.", "Bye."),
        _edit("refs.bib", "Foo", "Baz"),
        _edit("./main.tex", "Bye.", "Bye now."),  # sees the first edit, same file
    ]
    result = run("edit_files", {"edits": edits})
    assert result == "Applied and pushed 3 edit(s) to 'main.tex', 'refs.bib'"
    assert "Bye now." in bare.git.show("HEAD:main.tex")
    assert "title={Baz}" in bare.git.show("HEAD:refs.bib")
    assert [c.message for c in bare.iter_commits()] == [
        "Edit main.tex, refs.bib",
        "initial commit",
    ]


@pytest.mark.parametrize(
    ("bad", "problem"),
    [
        (_edit("refs.bib", "absent", "x"), "old_string not found in 'refs.bib'"),
        (_edit("main.tex", "section", "x"), "appears more than once"),
        (_edit("nope.tex", "a", "b"), "File 'nope.tex' not found"),
    ],
)
def test_edit_files_writes_nothing_if_one_edit_fails(bare_repo, bad, problem):
    tmp_path, bare = bare_repo
    result = run("edit_files", {"edits": [_edit("main.tex", "Hello", "Bye"), bad]})
    assert result.startswith("Error:")
    assert problem in result
    assert "edit 2 of 2" in result
    assert not Repo(tmp_path / "overleaf_cache" / PROJECT_ID).is_dirty()
    assert len(list(bare.iter_commits())) == 1


@pytest.mark.parametrize("failing", ["write", "commit"])
def test_edit_files_restores_files_when_saving_fails(bare_repo, monkeypatch, failing):
    tmp_path, _ = bare_repo
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    run("list_files", {})
    before = (clone_path / "main.tex").read_bytes()
    real_write = tools._write

    def fail(*args, **kwargs):
        raise OSError("disk full")

    def write(repo_path: Path, path: Path, data: bytes) -> None:
        if path.name == "refs.bib" and b"Baz" in data:
            fail()
        real_write(repo_path, path, data)

    edits = [_edit("main.tex", "Hello", "Bye"), _edit("refs.bib", "Foo", "Baz")]
    with monkeypatch.context() as patched:
        if failing == "write":
            patched.setattr(tools, "_write", write)
        else:
            patched.setattr(IndexFile, "commit", fail)
        with pytest.raises(OSError, match="disk full"):
            run("edit_files", {"edits": edits})
    assert (clone_path / "main.tex").read_bytes() == before
    assert Repo(clone_path).git.status("--porcelain") == ""
    assert run("edit_files", {"edits": edits}).startswith("Applied and pushed")


def test_edit_files_dry_run(bare_repo):
    tmp_path, bare = bare_repo
    args = {"edits": [_edit("main.tex", "Hello", "Bye")], "dry_run": True}
    assert run("edit_files", args).startswith("Dry run: would apply 1 edit(s) to 'main.tex'")
    assert not Repo(tmp_path / "overleaf_cache" / PROJECT_ID).is_dirty()
    assert len(list(bare.iter_commits())) == 1


def test_push_pending_sends_waiting_commits(bare_repo):
    tmp_path, bare = bare_repo
    for name in ("a.tex", "b.tex"):
        run("create_file", {"file_path": name, "content": name, "push": False})
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")

    result = run("push_pending", {})
    assert result.startswith("Pushed 2 commit(s):")
    assert "Add a.tex" in result
    assert {"a.tex", "b.tex"} <= {b.path for b in bare.head.commit.tree}
    assert bare.git.show("HEAD:refs.bib") == "theirs"
    assert run("push_pending", {}).startswith("Nothing to push")


def test_push_pending_keeps_commits_when_rejected(bare_repo):
    """Nothing can recreate these commits, so a rejection must not undo them."""
    tmp_path, bare = bare_repo
    run("create_file", {"file_path": "a.tex", "content": "A", "push": False})
    hook = Path(bare.git_dir) / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    result = run("push_pending", {})
    assert result.startswith("Error: Overleaf rejected the push")
    assert "undone" not in result
    assert (tmp_path / "overleaf_cache" / PROJECT_ID / "a.tex").exists()
    hook.unlink()
    assert run("push_pending", {}).startswith("Pushed 1 commit(s):")


@pytest.mark.parametrize(
    ("before", "title", "after"),
    [
        pytest.param(
            "\\section{The \\textbf{big} \\emph{\\textbf{x}}}\nold\n\\section{Next}\nn\n",
            "The \\textbf{big} \\emph{\\textbf{x}}",
            "\\section{The \\textbf{big} \\emph{\\textbf{x}}}\nNEW\n\\section{Next}\nn\n",
            id="nested-braces",
        ),
        pytest.param(
            "\\section{Set \\{a\\}}\nold\n\\section{Next}\nn\n",
            "Set \\{a\\}",
            "\\section{Set \\{a\\}}\nNEW\n\\section{Next}\nn\n",
            id="escaped-braces",
        ),
        pytest.param(
            "\\section[S{]}]{Long}\nold\n\\section{Next}\nn\n",
            "Long",
            "\\section[S{]}]{Long}\nNEW\n\\section{Next}\nn\n",
            id="short-title",
        ),
        pytest.param(
            "\\section{A}\nold\n\\section*[S]{Long}\nkeep\n",
            "A",
            "\\section{A}\nNEW\n\\section*[S]{Long}\nkeep\n",
            id="short-title-neighbour-is-kept",
        ),
        pytest.param(
            "% \\section{A}\n5\\% \\\\\\section{A}\nold\n\\section{B}\nn\n",
            "A",
            "% \\section{A}\n5\\% \\\\\\section{A}\nNEW\n\\section{B}\nn\n",
            id="commented-out-heading",
        ),
        pytest.param(
            "\\section{A}\nold\n\\end{document}\n",
            "A",
            "\\section{A}\nNEW\n\\end{document}\n",
            id="last-section-keeps-end-document",
        ),
        pytest.param(
            "\\section{A}\nold\n\\section{Unclosed\nkeep\n\\section{B}\nn\n",
            "A",
            "\\section{A}\nNEW\n\\section{Unclosed\nkeep\n\\section{B}\nn\n",
            id="unclosed-neighbour-is-kept",
        ),
        pytest.param(
            "\\section{A}\nold\n\\section{Open\n\\section{B}\nn\n}\n",
            "A",
            "\\section{A}\nNEW\n\\section{Open\n\\section{B}\nn\n}\n",
            id="unclosed-neighbour-closed-later",
        ),
        pytest.param(
            "\\section{A}\na\n\\subsection{A}\nb\n\\section{B}\n\\sectionmark{x}\nold\n",
            "B",
            "\\section{A}\na\n\\subsection{A}\nb\n\\section{B}\nNEW\n",
            id="sectionmark-is-not-a-heading",
        ),
        pytest.param(
            "\\paragraph{A} old \\url{https://x.org/a%20b}. \\paragraph{B} keep\n",
            "A",
            "\\paragraph{A}\nNEW\n\\paragraph{B} keep\n",
            id="percent-in-url",
        ),
        pytest.param(
            "\\paragraph{A} old \\href{https://x.org/{a}%20b}{t}. \\paragraph{B} keep\n",
            "A",
            "\\paragraph{A}\nNEW\n\\paragraph{B} keep\n",
            id="percent-in-href",
        ),
        pytest.param(
            "\\paragraph{A} old \\verb|50%| and \\verb*+%+. \\paragraph{B} keep\n",
            "A",
            "\\paragraph{A}\nNEW\n\\paragraph{B} keep\n",
            id="percent-in-verb",
        ),
        pytest.param(
            "\\section{A}\n\\begin{lstlisting}[language=TeX]\n\\section{Fake}\n\\end{document}\n\\end{lstlisting}\n\\verb|\\end{document}|\n\\section{B}\nold\n\\end{document}\n",
            "B",
            "\\section{A}\n\\begin{lstlisting}[language=TeX]\n\\section{Fake}\n\\end{document}\n\\end{lstlisting}\n\\verb|\\end{document}|\n\\section{B}\nNEW\n\\end{document}\n",
            id="end-document-in-a-listing",
        ),
    ],
)
def test_update_section_changes_only_the_body(bare_repo, before, title, after):
    """Everything outside the section's body must reach Overleaf unchanged."""
    _, bare = bare_repo
    run("rewrite_file", {"file_path": "main.tex", "content": before})
    args = {"file_path": "main.tex", "section_title": title}
    assert "old" in run("get_section_content", args)
    assert "and pushed" in run("update_section", {**args, "new_content": "NEW"})
    assert bare.git.show("HEAD:main.tex", strip_newline_in_stdout=False) == after


def test_sync_project_refreshes(bare_repo):
    # First call clones (no local copy yet); second call on the now-existing
    # clone is the "Synced" path we want to verify.
    run("list_files", {})  # triggers the initial clone
    result = run("sync_project", {})
    assert "Synced project" in result


def test_sync_project_warns_on_dirty(bare_repo):
    """If local clone has uncommitted changes, sync_project must refuse."""
    tmp_path, bare = bare_repo
    # Force a dirty state by touching a file after the clone
    run("list_files", {})  # triggers clone
    (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").write_text("dirty")
    result = run("sync_project", {})
    assert result.startswith("Error syncing: Local changes exist")


# ---------------------------------------------------------------------------
# DELETE branch
# ---------------------------------------------------------------------------


def test_delete_file_removes_and_commits(bare_repo):
    tmp_path, bare = bare_repo
    result = run("delete_file", {"file_path": "refs.bib"})
    assert "Deleted and pushed" in result
    assert not (tmp_path / "overleaf_cache" / PROJECT_ID / "refs.bib").exists()


def test_delete_file_missing(bare_repo):
    result = run("delete_file", {"file_path": "does_not_exist.tex"})
    assert "not found" in result


# ---------------------------------------------------------------------------
# Inline credential override path (cuts through config file)
# ---------------------------------------------------------------------------


def test_inline_credentials_override_config(bare_repo):
    """Inline git_token + project_id should bypass the config lookup."""
    # Remove the configured project so resolve_project would otherwise fail
    result = run(
        "list_files",
        {
            "git_token": "inline-token",
            "project_id": PROJECT_ID,
        },
    )
    assert "main.tex" in result


# ---------------------------------------------------------------------------
# Several servers, killed servers, slow networks
# ---------------------------------------------------------------------------


_WORKER = """
import asyncio, sys
from overleaf_mcp import tools

async def main():
    for i in range(4):
        print(await tools.create_file(f"w{sys.argv[1]}_{i}.tex", "x"))

asyncio.run(main())
"""


def test_servers_sharing_a_clone_take_turns(bare_repo):
    """Each Claude session starts its own server, all on the same clone."""
    tmp_path, bare = bare_repo
    run("list_files", {})
    env = {
        **os.environ,
        "OVERLEAF_CONFIG_FILE": str(tmp_path / "none.json"),
        "OVERLEAF_PROJECT_ID": PROJECT_ID,
        "OVERLEAF_GIT_TOKEN": "t",
        "OVERLEAF_GIT_URL": git_ops.OVERLEAF_GIT_URL,
        "OVERLEAF_TEMP_DIR": str(git_ops.TEMP_DIR),
    }
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", _WORKER, str(n)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for n in range(3)
    ]
    output = "".join(w.communicate(timeout=120)[0] for w in workers)
    assert output.count("Created and pushed") == 12, output
    assert len([b for b in bare.head.commit.tree if b.name.startswith("w")]) == 12
    assert Repo(tmp_path / "overleaf_cache" / PROJECT_ID).git.status("--porcelain") == ""


def test_waiting_for_another_server_gives_up(bare_repo, monkeypatch):
    run("list_files", {})
    monkeypatch.setenv("OVERLEAF_GIT_TIMEOUT", "0.1")
    holder = os.open(Path(git_ops.TEMP_DIR) / f"{PROJECT_ID}.lock", os.O_RDWR)
    try:
        assert git_ops._try_lock(holder, shared=False)
        with pytest.raises(TimeoutError, match="Another overleaf-mcp server"):
            run("sync_project", {})
    finally:
        os.close(holder)


def test_timed_out_fetch_never_moves_the_clone(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()
    clone = Repo(tmp_path / "overleaf_cache" / PROJECT_ID)
    before = clone.head.commit.hexsha
    real_fetch, finished = Remote.fetch, threading.Event()

    def slow_fetch(self, *args, **kwargs):
        time.sleep(0.6)
        try:
            return real_fetch(self, *args, **kwargs)
        finally:
            finished.set()

    async def read_then_wait() -> str:
        result = await execute_tool("read_file", {"file_path": "refs.bib"})
        await asyncio.to_thread(finished.wait, 10)
        await asyncio.sleep(0.3)
        return result

    with monkeypatch.context() as patched:
        patched.setattr(Remote, "fetch", slow_fetch)
        patched.setenv("OVERLEAF_GIT_TIMEOUT", "0.2")
        assert "timed out" in asyncio.run(read_then_wait())
    assert finished.is_set()
    assert clone.head.commit.hexsha == before
    # The late fetch must not make the clone look fresh.
    assert "theirs" in run("read_file", {"file_path": "refs.bib"})


def test_timed_out_push_says_what_to_do(bare_repo, monkeypatch):
    run("list_files", {})
    real_process, finished = Git._call_process, threading.Event()

    def slow_push(self, method, *args, **kwargs):
        if method != "push":
            return real_process(self, method, *args, **kwargs)
        time.sleep(1.5)
        try:
            return real_process(self, method, *args, **kwargs)
        finally:
            finished.set()

    async def edit_then_wait() -> str:
        args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
        result = await execute_tool("edit_file", args)
        await asyncio.to_thread(finished.wait, 10)
        return result

    with monkeypatch.context() as patched:
        patched.setattr(Git, "_call_process", slow_push)
        patched.setenv("OVERLEAF_GIT_TIMEOUT", "1")
        result = asyncio.run(edit_then_wait())
    assert result.startswith("Error: committed locally")
    assert "do not repeat the edit" in result


@pytest.mark.parametrize("damage", ["empty", "no-repo"])
def test_broken_clone_is_set_aside(bare_repo, damage):
    tmp_path, _ = bare_repo
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / ".git").mkdir(parents=True)
    if damage == "no-repo":
        (clone_path / "notes.tex").write_text("keep me")
    tool = "read_file" if damage == "empty" else "sync_project"
    result = run(tool, {"file_path": "main.tex"} if damage == "empty" else {})
    assert "Hello" in result or result.startswith("Synced")
    aside = list(clone_path.parent.glob(f"{PROJECT_ID}.broken-*"))
    assert len(aside) == 1
    assert (aside[0] / "notes.tex").exists() == (damage == "no-repo")


def test_failed_clone_leaves_nothing_behind(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo

    def half_clone(url, to_path, **kwargs):
        (Path(to_path) / ".git").mkdir(parents=True)
        raise GitCommandError("clone", 128, b"early EOF")

    with monkeypatch.context() as patched:
        patched.setattr(git_ops.Repo, "clone_from", half_clone)
        with pytest.raises(GitCommandError):
            run("read_file", {"file_path": "main.tex"})
    left = [p.name for p in (tmp_path / "overleaf_cache").iterdir()]
    assert all(name.endswith(".lock") for name in left)
    assert "Hello" in run("read_file", {"file_path": "main.tex"})


def test_slow_clone_is_not_started_twice(bare_repo, monkeypatch):
    """A clone that timed out goes on. Retries must neither repeat nor delete it."""
    tmp_path, _ = bare_repo
    real_clone, calls = Repo.clone_from, []
    release, finished = threading.Event(), threading.Event()

    def slow_clone(url, to_path, **kwargs):
        calls.append(to_path)
        os.utime(to_path, (time.time() - 7200,) * 2)  # as after two hours of downloading
        release.wait(10)
        try:
            return real_clone(url, to_path, **kwargs)
        finally:
            finished.set()

    async def retry_while_cloning() -> None:
        args = {"file_path": "main.tex"}
        for tool, tool_args in (("read_file", args), ("read_file", args), ("sync_project", {})):
            try:
                result = await execute_tool(tool, tool_args)
            except asyncio.TimeoutError as e:
                result = str(e)
            assert "still being downloaded" in result
        assert len(calls) == 1
        assert Path(calls[0]).exists()
        release.set()
        await asyncio.to_thread(finished.wait, 10)

    with monkeypatch.context() as patched:
        patched.setattr(git_ops.Repo, "clone_from", slow_clone)
        patched.setenv("OVERLEAF_GIT_TIMEOUT", "0.3")
        asyncio.run(retry_while_cloning())
    assert "Hello" in run("read_file", {"file_path": "main.tex"})
    assert len(calls) == 1


def test_clone_folder_of_a_killed_server_is_removed(bare_repo):
    tmp_path, _ = bare_repo
    cache = tmp_path / "overleaf_cache"
    leftover = cache / f".{PROJECT_ID}.cloning-abc"
    others = [cache / f".{PROJECT_ID}-v2.cloning-abc", cache / f".{PROJECT_ID}.backup"]
    for folder in (leftover, *others):
        (folder / ".git").mkdir(parents=True)
    run("list_files", {})
    assert not leftover.exists()
    assert all(folder.exists() for folder in others)


def test_files_that_block_nothing_are_not_stashed(bare_repo):
    tmp_path, _ = bare_repo
    clone = _diverge(tmp_path, "refs.bib")
    notes = Path(clone.working_dir) / "notes.txt"
    notes.write_text("mine")
    assert run("sync_project", {}).startswith("Synced")
    assert notes.read_text() == "mine"
    assert clone.git.stash("list") == ""


@pytest.mark.parametrize("leftover", ["refs.bib", "né w.tex", "fig[1].tex", "folder/part.tex"])
def test_stash_takes_only_what_is_in_the_way(bare_repo, leftover):
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / leftover).parent.mkdir(exist_ok=True)
    (clone_path / leftover).write_text("half written")
    (clone_path / "notes.txt").write_text("mine")
    # Overleaf adds a file where the clone has a folder, in the last case.
    incoming = leftover.split("/")[0]
    _collaborator_edits(tmp_path, incoming, "theirs\n")

    git_ops._LAST_PULL.clear()
    assert "git stash" in run("list_files", {})
    assert (clone_path / incoming).read_text() == "theirs\n"
    assert (clone_path / "notes.txt").read_text() == "mine"


def test_refresh_that_stashed_is_not_reported_as_failed(bare_repo):
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "new.tex").write_text("half created")
    _collaborator_edits(tmp_path, "new.tex", "theirs\n")
    result = run("sync_project", {})
    assert result.startswith("Synced")
    assert "git stash" in result


def test_stash_that_does_not_help_is_put_back(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _diverge(tmp_path, "refs.bib")
    (Path(clone.working_dir) / "notes.txt").write_text("mine")

    def fail(self, *args, **kwargs):
        raise GitCommandError("rebase", 1, b"some other problem")

    monkeypatch.setattr(Git, "rebase", fail, raising=False)
    result = run("read_file", {"file_path": "main.tex"})
    assert "some other problem" in result
    assert (Path(clone.working_dir) / "notes.txt").read_text() == "mine"
    assert clone.git.stash("list") == ""


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
def test_failing_post_commit_hook_undoes_the_commit(bare_repo):
    """Git runs it after moving HEAD, so restoring the files alone isn't enough."""
    tmp_path, bare = bare_repo
    clone = _cloned(tmp_path)
    before = clone.head.commit.hexsha
    hook = Path(clone.git_dir) / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
    with pytest.raises(HookExecutionError):
        run("edit_file", args)
    assert clone.head.commit.hexsha == before
    assert clone.git.status("--porcelain") == ""
    hook.unlink()
    run("create_file", {"file_path": "other.tex", "content": "x"})
    assert list(bare.head.commit.stats.files) == ["other.tex"]


@pytest.mark.parametrize("lock", ["index.lock", "refs/remotes/origin/HEAD.lock"])
def test_lock_file_of_a_dead_git_is_cleared(bare_repo, lock):
    tmp_path, _ = bare_repo
    run("list_files", {})
    path = tmp_path / "overleaf_cache" / PROJECT_ID / ".git" / lock
    path.touch()
    args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
    if lock == "index.lock":  # a recent one may belong to a live process
        with pytest.raises(GitCommandError, match=r"index\.lock"):
            run("edit_file", args)
    os.utime(path, (time.time() - 3600,) * 2)
    assert run("edit_file", args).startswith("Edited and pushed")
    assert not path.exists()


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_file", {"file_path": "new/n.tex", "content": "x"}),
        ("edit_file", {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}),
        ("rewrite_file", {"file_path": "main.tex", "content": "x"}),
        (
            "update_section",
            {"file_path": "main.tex", "section_title": "Methods", "new_content": "x"},
        ),
        ("delete_file", {"file_path": "refs.bib"}),
    ],
)
def test_failed_save_is_undone(bare_repo, monkeypatch, tool, args):
    """Otherwise the next edit would commit and push the change that 'failed'."""
    tmp_path, bare = bare_repo
    run("list_files", {})

    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(IndexFile, "commit", fail)
        with pytest.raises(OSError, match="disk full"):
            run(tool, args)
    assert Repo(tmp_path / "overleaf_cache" / PROJECT_ID).git.status("--porcelain") == ""
    run("create_file", {"file_path": "other.tex", "content": "x"})
    assert list(bare.head.commit.stats.files) == ["other.tex"]


def test_cancelled_save_finishes_before_the_lock_is_released(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    real_commit, started = IndexFile.commit, threading.Event()

    def slow_commit(self, *args, **kwargs):
        started.set()
        time.sleep(0.5)
        return real_commit(self, *args, **kwargs)

    async def cancel_midway() -> str:
        args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
        task = asyncio.create_task(execute_tool("edit_file", {**args, "push": False}))
        await asyncio.to_thread(started.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return clone.git.status("--porcelain")

    with monkeypatch.context() as patched:
        patched.setattr(IndexFile, "commit", slow_commit)
        assert asyncio.run(cancel_midway()) == ""
    assert "Edit main.tex" in clone.head.commit.message


def test_leftovers_of_a_killed_edit_are_stashed(bare_repo):
    """They blocked every refresh once Overleaf changed the same file."""
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("half written")
    (clone_path / "new.tex").write_text("half created")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    _collaborator_edits(tmp_path, "new.tex", "theirs too\n")
    git_ops._LAST_PULL.clear()

    result = run("read_file", {"file_path": "refs.bib"})
    assert "theirs" in result
    assert "git stash" in result
    clone = Repo(clone_path)
    assert "half written" in clone.git.stash("show", "-p")
    assert "refresh" not in run("read_file", {"file_path": "new.tex"})
    assert run("sync_project", {}).startswith("Synced")


def test_leftovers_and_unpushed_commits_together(bare_repo):
    tmp_path, bare = bare_repo
    run("create_file", {"file_path": "mine.tex", "content": "mine", "push": False})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("half written")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()

    result = run("read_file", {"file_path": "refs.bib"})
    assert "theirs" in result
    assert "git stash" in result
    assert "Pushed 1 commit(s)" in run("push_pending", {})
    assert "mine.tex" in [b.name for b in bare.head.commit.tree]


def test_failed_stash_does_not_look_fresh(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("half written")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()

    def fail(self, *args, **kwargs):
        raise GitCommandError("stash", 1, b"disk full")

    monkeypatch.setattr(Git, "stash", fail, raising=False)
    for _ in range(2):
        assert "disk full" in run("read_file", {"file_path": "refs.bib"})


def test_default_project_may_be_a_display_name(bare_repo):
    config = json.loads(Path(config_mod.CONFIG_FILE).read_text())
    key = next(iter(config["projects"]))
    config["projects"][key]["name"] = "My Paper"
    config["defaultProject"] = "My Paper"
    Path(config_mod.CONFIG_FILE).write_text(json.dumps(config))
    config_mod._CONFIG_CACHE = None
    assert "Hello" in run("read_file", {"file_path": "main.tex"})
    assert "Hello" in run("read_file", {"file_path": "main.tex", "project_name": "My Paper"})


# ---------------------------------------------------------------------------
# Whole-server review findings
# ---------------------------------------------------------------------------


def test_repeated_section_title_is_not_guessed(bare_repo):
    text = "\\section{Results}\none\n\\section{Mid}\n\\section{Results}\ntwo\n"
    run("create_file", {"file_path": "dup.tex", "content": text})
    args = {"file_path": "dup.tex", "section_title": "results"}
    assert run("update_section", {**args, "new_content": "X"}).startswith("Error: 2 sections")
    assert text in run("read_file", {"file_path": "dup.tex"})
    assert "2 sections have this title" in run("get_section_content", args)


def test_folder_is_not_a_file(bare_repo):
    run("create_file", {"file_path": "chapters/a.tex", "content": "x"})
    for tool, args in {
        "read_file": {},
        "get_sections": {},
        "delete_file": {},
        "rewrite_file": {"content": "x"},
        "edit_file": {"old_string": "x", "new_string": "y"},
    }.items():
        result = run(tool, {"file_path": "chapters", **args})
        assert result.startswith("Error: File 'chapters' not found"), tool


def test_get_diff_ignores_the_users_git_settings(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    (tmp_path / "overleaf_cache" / PROJECT_ID / "main.tex").write_text("changed\n")
    settings = tmp_path / "gitconfig"
    settings.write_text("[diff]\n\texternal = false\n[color]\n\tui = always\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    assert "\n+changed" in run("get_diff", {})
    assert "\x1b" not in run("get_diff", {"mode": "stat"})
    # A file name is not a revision.
    assert run("get_diff", {"from_ref": "main.tex"}).startswith("Error getting diff:")


def test_timeout_says_what_happened(bare_repo, monkeypatch):
    run("list_files", {})
    monkeypatch.setenv("OVERLEAF_GIT_TIMEOUT", "0.00001")
    with pytest.raises(asyncio.TimeoutError, match="OVERLEAF_GIT_TIMEOUT"):
        run("sync_project", {})


def test_config_names_the_missing_field(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text('{"projects": {"thesis": {"projectId": "p"}}}')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(config))
    with pytest.raises(ValueError, match="'thesis'.*has no gitToken"):
        run("list_projects", {})


def test_cancelled_writer_does_not_strand_a_reader():
    """Python 3.10 loses the wake-up when the writer is cancelled in the same tick."""

    async def _run():
        lock, release = git_ops._RWLock(), asyncio.Event()

        async def first():
            async with lock.exclusive():
                await release.wait()
            writer.cancel()

        async def use(access):
            async with access:
                pass

        holder = asyncio.create_task(first())
        await asyncio.sleep(0)
        reader = asyncio.create_task(use(lock.shared()))
        await asyncio.sleep(0)
        writer = asyncio.create_task(use(lock.exclusive()))
        await asyncio.sleep(0)
        release.set()
        await holder
        await asyncio.wait_for(reader, 2)

    asyncio.run(_run())


@pytest.mark.parametrize("staged", [True, False])
def test_edit_never_publishes_what_a_killed_edit_left(bare_repo, staged):
    tmp_path, bare = bare_repo
    clone = _cloned(tmp_path)
    (Path(clone.working_dir) / "main.tex").write_text("cut off")
    if staged:
        clone.index.add(["main.tex"])
    result = run("create_file", {"file_path": "new.tex", "content": "x"})
    assert result.startswith("Created and pushed") and "git stash" in result
    assert "Hello" in bare.git.show("HEAD:main.tex")
    assert clone.git.show("stash@{0}:main.tex") == "cut off"
    # Editing the same file must not start from the leftover either.
    (Path(clone.working_dir) / "main.tex").write_text("Hello, cut off")
    edit = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
    assert run("edit_file", edit).startswith("Edited and pushed")
    assert "cut off" not in bare.git.show("HEAD:main.tex")


def test_edits_keep_the_other_line_endings(bare_repo):
    tmp_path, bare = bare_repo
    path = tmp_path / "overleaf_cache" / PROJECT_ID / "mixed.tex"
    run("list_files", {})
    text = b"\\section{A}\r\none\r\n\\section{B}\ntwo\rend\n"
    path.write_bytes(text)
    clone = Repo(path.parent)
    clone.index.add(["mixed.tex"])
    clone.index.commit("add mixed.tex")

    def edited(old: bytes, new: bytes) -> bool:
        nonlocal text
        text = text.replace(old, new)
        return path.read_bytes() == text

    args = {"file_path": "mixed.tex"}
    run("edit_file", {**args, "old_string": "{A}\none", "new_string": "{A}\n1"})
    assert edited(b"one", b"1")
    run("edit_files", {"edits": [_edit("mixed.tex", "two", "2")]})
    assert edited(b"two", b"2")
    run("update_section", {**args, "section_title": "A", "new_content": "x\ny"})
    assert edited(b"\r\n1\r\n", b"\r\nx\r\ny\r\n")
    run("edit_file", {**args, "old_string": "x\r\ny", "new_string": "p\r\nq"})
    assert edited(b"x\r\ny", b"p\r\nq")


@pytest.mark.parametrize(
    ("old", "error"),
    [("aa", "Error: old_string appears more than once"), ("", "Error: old_string is empty")],
)
def test_unclear_match_is_refused(bare_repo, old, error):
    run("create_file", {"file_path": "a.tex", "content": "aaa"})
    edit = {"file_path": "a.tex", "old_string": old, "new_string": "b"}
    assert run("edit_file", edit).startswith(error)
    assert run("edit_files", {"edits": [edit]}).startswith(error)


@pytest.mark.parametrize(
    "heading",
    [
        "\\section[Short% ]\n title]{B}",
        "\\section%\n{B}",
        "\\section*% note\n  {B}",
        "\\section [s]% x\n{B}",
        "\\section *{B}",
    ],
)
def test_heading_split_by_a_comment_is_still_a_boundary(heading):
    text = f"\\section{{A}}\none\n{heading}\ntwo\n"
    sections = parse_sections(text)
    assert [s["title"] for s in sections] == ["A", "B"]
    assert text[sections[0]["body_pos"] : sections[0]["end_pos"]] == "\none\n"
    assert not parse_sections("\\sectionmark{B}")


def test_late_push_does_not_publish_a_local_only_edit(bare_repo, monkeypatch):
    """A push that timed out before Git started must send only its own commit."""
    _, bare = bare_repo
    run("list_files", {})
    real_process = Git._call_process
    started, go_on, finished = threading.Event(), threading.Event(), threading.Event()

    def held_push(self, method, *args, **kwargs):
        if method != "push":
            return real_process(self, method, *args, **kwargs)
        started.set()
        go_on.wait(20)
        try:
            return real_process(self, method, *args, **kwargs)
        finally:
            finished.set()

    async def _run():
        first = {"file_path": "one.tex", "content": "1"}
        with monkeypatch.context() as patched:
            patched.setenv("OVERLEAF_GIT_TIMEOUT", "1")
            assert "did not finish in time" in await execute_tool("create_file", first)
        assert started.is_set()
        private = {"file_path": "private.tex", "content": "2", "push": False}
        assert (await execute_tool("create_file", private)).startswith("Created '")
        go_on.set()
        await asyncio.to_thread(finished.wait, 20)

    monkeypatch.setattr(Git, "_call_process", held_push)
    asyncio.run(_run())
    published = {blob.path for blob in bare.head.commit.tree}
    assert "one.tex" in published and "private.tex" not in published


def test_cancelling_does_not_keep_a_rejected_edit(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    before = clone.head.commit.hexsha
    _before_push(monkeypatch, lambda: _collaborator_edits(tmp_path, "refs.bib", "theirs\n"))
    real_undo, undoing = tools._undo_commit, threading.Event()

    def undo(repo):
        undoing.set()
        time.sleep(0.3)
        real_undo(repo)

    monkeypatch.setattr(tools, "_undo_commit", undo)

    async def _run():
        args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
        call = asyncio.create_task(execute_tool("edit_file", args))
        await asyncio.to_thread(undoing.wait, 20)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(_run())
    assert clone.head.commit.hexsha == before


def test_repairs_finish_before_the_lock_is_released(bare_repo, monkeypatch):
    """They used to run in the thread that a timeout abandons."""
    run("list_files", {})
    real_open, done = git_ops._open_repo, []

    def slow_open(repo_path):
        time.sleep(0.5)
        repo = real_open(repo_path)
        done.append(True)
        return repo

    monkeypatch.setattr(git_ops, "_open_repo", slow_open)
    monkeypatch.setenv("OVERLEAF_GIT_TIMEOUT", "0.1")
    git_ops._LAST_PULL.clear()

    async def _run():
        await execute_tool("list_files", {})
        assert done == [True]  # checked here: asyncio.run() waits for abandoned threads

    asyncio.run(_run())


@pytest.mark.parametrize("end", ["\\end {document}", "\\end%\n{document}"])
def test_end_of_document_may_be_split(end):
    text = f"\\section{{A}}\none\n{end}\nnotes\n"
    assert text[parse_sections(text)[0]["end_pos"] :] == f"{end}\nnotes\n"


def test_edit_never_publishes_a_change_that_is_only_staged(bare_repo):
    tmp_path, bare = bare_repo
    clone = _cloned(tmp_path)
    path = Path(clone.working_dir) / "main.tex"
    before = path.read_bytes()
    path.write_text("staged")
    clone.index.add(["main.tex"])
    path.write_bytes(before)
    _collaborator_edits(tmp_path, "main.tex", "Hello from Overleaf\n")  # used to block the refresh
    assert run("create_file", {"file_path": "new.tex", "content": "x"}).startswith("Created")
    assert "Hello from Overleaf" in bare.git.show("HEAD:main.tex")


def test_file_of_a_killed_create_is_not_part_of_the_project(bare_repo):
    tmp_path, bare = bare_repo
    clone = _cloned(tmp_path)
    (Path(clone.working_dir) / "new.tex").write_text("abandoned")
    edit = {"file_path": "new.tex", "old_string": "abandoned", "new_string": "x"}
    assert run("edit_file", edit).startswith("Error: File 'new.tex' not found")
    result = run("create_file", {"file_path": "new.tex", "content": "mine"})
    assert result.startswith("Created and pushed") and "git stash" in result
    assert bare.git.show("HEAD:new.tex") == "mine"
    assert "abandoned" in clone.git.stash("show", "-p", "--include-untracked")


@pytest.mark.parametrize("content", ["Bye", None])
def test_dry_runs_and_refused_edits_leave_local_work_alone(bare_repo, content):
    tmp_path, _ = bare_repo
    run("list_files", {})
    notes = tmp_path / "overleaf_cache" / PROJECT_ID / "refs.bib"
    notes.write_text("my local work")
    edit = {"file_path": "main.tex", "old_string": "Hello" if content else "absent"}
    run("edit_file", {**edit, "new_string": "Bye", "dry_run": bool(content)})
    assert notes.read_text() == "my local work"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows forbids '*' in names")
def test_deleting_a_file_named_like_a_pattern_deletes_only_that_file(bare_repo):
    _, bare = bare_repo
    run("create_file", {"file_path": "*.tex", "content": "star"})
    assert run("delete_file", {"file_path": "*.tex"}).startswith("Deleted and pushed")
    names = [blob.path for blob in bare.head.commit.tree]
    assert "main.tex" in names and "*.tex" not in names


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need a privilege")
def test_symbolic_links_are_not_edited(bare_repo):
    tmp_path, bare = bare_repo
    clone = _cloned(tmp_path)
    (Path(clone.working_dir) / "alias.tex").symlink_to("main.tex")
    clone.index.add(["alias.tex"])
    clone.index.commit("add alias")
    with pytest.raises(ValueError, match="symbolic link"):
        run("delete_file", {"file_path": "alias.tex"})
    assert "Hello" in run("read_file", {"file_path": "alias.tex"})
    assert "Hello" in bare.git.show("HEAD:main.tex")


def test_name_that_differs_only_in_case(bare_repo):
    """On macOS and Windows it is the same file, and must not be replaced."""
    tmp_path, bare = bare_repo
    run("list_files", {})
    if not (tmp_path / "overleaf_cache" / PROJECT_ID / "MAIN.tex").exists():
        pytest.skip("this file system tells them apart")
    with pytest.raises(ValueError, match="did you mean 'main.tex'"):
        run("create_file", {"file_path": "MAIN.tex", "content": "x"})
    assert "Hello" in bare.git.show("HEAD:main.tex")


def test_cancelling_during_a_push_that_is_rejected_undoes_the_edit(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    before = clone.head.commit.hexsha
    _before_push(monkeypatch, lambda: _collaborator_edits(tmp_path, "refs.bib", "theirs\n"))
    real_process, pushing = Git._call_process, threading.Event()

    def slow_push(self, method, *args, **kwargs):
        if method == "push" and str(self.working_dir) == str(clone.working_dir):
            pushing.set()
            time.sleep(0.5)
        return real_process(self, method, *args, **kwargs)

    monkeypatch.setattr(Git, "_call_process", slow_push)

    async def _run():
        args = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
        call = asyncio.create_task(execute_tool("edit_file", args))
        assert await asyncio.to_thread(pushing.wait, 20)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(_run())
    assert clone.head.commit.hexsha == before


@pytest.mark.parametrize(
    "code",
    [
        "\\lstinline[language=TeX]|50%|",
        "\\verb[50%[",
        "\\verb*_50%_",
        "\\lstinline{50%}",
        "\\mintinline[breaklines]{tex}|50%|",
    ],
)
def test_percent_in_inline_code_is_not_a_comment(code):
    sections = parse_sections(f"\\section{{A}}\n{code} \\section{{B}}\nb\n")
    assert [s["title"] for s in sections] == ["A", "B"]


def test_headings_in_the_preamble_are_not_sections():
    text = (
        "\\begin{filecontents}{x.tex}\n\\begin{document}\\section{X}\n\\end{filecontents}\n"
        "\\newcommand{\\results}{\\section{Results}}\n"
        "\\begin{document}\n\\section{A}\na\n\\end{document}\n"
    )
    assert [s["title"] for s in parse_sections(text)] == ["A"]


def test_failed_save_puts_local_work_back(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("my local work")
    (clone_path / "new.tex").write_text("mine too")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(IndexFile, "commit", fail)
    with pytest.raises(OSError, match="disk full"):
        run("create_file", {"file_path": "new.tex", "content": "x"})
    assert (clone_path / "refs.bib").read_text() == "my local work"
    assert (clone_path / "new.tex").read_text() == "mine too"
    assert Repo(clone_path).git.stash("list") == ""


def test_symbolic_link_checked_out_as_a_file_is_not_edited(bare_repo):
    """Git for Windows writes the link's target into a plain file."""
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    clone.git.config("core.symlinks", "false")
    (Path(clone.working_dir) / "alias.tex").write_text("main.tex")
    blob = clone.git.hash_object("-w", "alias.tex")
    clone.git.update_index("--add", "--cacheinfo", f"120000,{blob},alias.tex")
    clone.git.commit("--no-gpg-sign", "--no-verify", "-m", "add alias")
    with pytest.raises(ValueError, match="symbolic link"):
        run("rewrite_file", {"file_path": "alias.tex", "content": "x"})


def test_cache_that_expires_midway_does_not_leave_commits_behind(bare_repo, monkeypatch):
    """The freshness check ran twice, and the second answer decided whether to fetch."""
    tmp_path, _ = bare_repo
    run("list_files", {})
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    answers = [False, True]  # stale when the read starts, fresh once it has the lock
    monkeypatch.setattr(git_ops, "_is_fresh", lambda key: answers.pop(0) if answers else False)
    clone = _cloned(tmp_path)
    assert clone.head.commit == clone.active_branch.tracking_branch().commit


def test_sync_checks_for_local_changes_off_the_event_loop(bare_repo, monkeypatch):
    run("list_files", {})
    threads = []

    def is_dirty(self, *args, **kwargs):
        threads.append(threading.current_thread())
        return False

    monkeypatch.setattr(Repo, "is_dirty", is_dirty)
    assert run("sync_project", {}).startswith("Synced")
    assert threads and threading.main_thread() not in threads


def test_unpushed_edit_survives_the_same_change_made_and_reverted_on_overleaf(bare_repo):
    tmp_path, bare = bare_repo
    before = bare.git.show("HEAD:refs.bib") + "\n"
    run("rewrite_file", {"file_path": "refs.bib", "content": "same\n", "push": False})
    _collaborator_edits(tmp_path, "refs.bib", "same\n")
    _collaborator_edits(tmp_path, "refs.bib", before)
    assert "Pushed 1 commit(s)" in run("push_pending", {})
    assert bare.git.show("HEAD:refs.bib") == "same"


def test_unpushed_edit_that_overleaf_already_has_is_dropped(bare_repo):
    tmp_path, bare = bare_repo
    run("rewrite_file", {"file_path": "refs.bib", "content": "same\n", "push": False})
    _collaborator_edits(tmp_path, "refs.bib", "same\n")
    assert run("push_pending", {}).startswith("Nothing to push")
    assert bare.head.commit.message == "collaborator edit"


def test_rollback_goes_on_if_a_file_cannot_be_restored(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("my local work")

    def fail(*args, **kwargs):
        raise PermissionError("read-only folder")

    with monkeypatch.context() as patched:
        patched.setattr(tools, "_write", fail)
        with pytest.raises(PermissionError, match="read-only folder"):
            run("rewrite_file", {"file_path": "main.tex", "content": "x"})
    assert (clone_path / "refs.bib").read_text() == "my local work"
    assert "Hello" in (clone_path / "main.tex").read_text()

    run("create_file", {"file_path": "notes.tex", "content": "notes"})
    (clone_path / "notes.tex").write_text("my local work")
    real_write, calls = tools._write, []

    def fail_after_the_first(*args):
        calls.append(args)
        if len(calls) > 1:
            fail()
        real_write(*args)

    monkeypatch.setattr(tools, "_write", fail_after_the_first)
    edits = [_edit("main.tex", "Hello", "Bye"), _edit("refs.bib", "Foo", "Baz")]
    with pytest.raises(PermissionError, match="read-only folder"):
        run("edit_files", {"edits": edits})
    assert len(calls) == 3  # both writes, and the restore of main.tex
    assert (clone_path / "notes.tex").read_text() == "my local work"


def test_read_that_waited_for_a_rejected_edit_refreshes(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    real_push, pushing, go_on = tools._push, asyncio.Event(), asyncio.Event()

    async def held_push(*args, **kwargs):
        pushing.set()
        await go_on.wait()
        _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
        return await real_push(*args, **kwargs)

    monkeypatch.setattr(tools, "_push", held_push)

    async def _run() -> tuple[str, str]:
        edit = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
        writer = asyncio.create_task(execute_tool("edit_file", edit))
        await pushing.wait()
        reader = asyncio.create_task(execute_tool("read_file", {"file_path": "refs.bib"}))
        await asyncio.sleep(0.1)  # it queues for the lock
        go_on.set()
        return await writer, await reader

    written, read = asyncio.run(_run())
    assert written.startswith("Error: Overleaf rejected the push")
    assert "theirs" in read


def test_file_contents_are_loaded_off_the_event_loop(bare_repo, monkeypatch):
    real_blob, threads = tools._blob, []

    def blob(repo, file):
        threads.append(threading.current_thread())
        return real_blob(repo, file)

    monkeypatch.setattr(tools, "_blob", blob)
    edit = {"file_path": "main.tex", "old_string": "Hello", "new_string": "Bye"}
    run("edit_file", edit)
    run("edit_files", {"edits": [_edit("main.tex", "Bye", "Hello")]})
    run("create_file", {"file_path": "a.tex", "content": "a"})
    run("rewrite_file", {"file_path": "a.tex", "content": "b"})
    run("delete_file", {"file_path": "a.tex", "dry_run": True})
    assert len(threads) >= 5 and threading.main_thread() not in threads


@pytest.mark.parametrize("unpushed", [True, False])
def test_automatic_stash_setting_leaves_no_conflict_markers(bare_repo, unpushed):
    tmp_path, _ = bare_repo
    run("list_files", {})
    if unpushed:
        run("create_file", {"file_path": "mine.tex", "content": "mine", "push": False})
    clone = Repo(tmp_path / "overleaf_cache" / PROJECT_ID)
    clone.git.config("rebase.autoStash", "true")
    clone.git.config("merge.autoStash", "true")
    (Path(clone.working_dir) / "refs.bib").write_text("uncommitted\n", newline="\n")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()
    result = run("read_file", {"file_path": "refs.bib"})
    assert "theirs" in result and "<<<<" not in result
    assert clone.git.show("stash@{0}:refs.bib") == "uncommitted"


def test_unreadable_file_does_not_hide_local_work(bare_repo, monkeypatch):
    """Windows programs can lock a file that Git just had access to."""
    tmp_path, _ = bare_repo
    run("list_files", {})
    clone_path = tmp_path / "overleaf_cache" / PROJECT_ID
    (clone_path / "refs.bib").write_text("my local work")
    real_read = Path.read_bytes

    def read_bytes(self):
        if self.name == "main.tex":
            raise PermissionError("locked")
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    with pytest.raises(PermissionError, match="locked"):
        run("rewrite_file", {"file_path": "main.tex", "content": "x"})
    assert (clone_path / "refs.bib").read_text() == "my local work"


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("read_file", {"file_path": "main.tex", "max_bytes": 1000}),
        ("get_sections", {"file_path": "main.tex"}),
        ("get_section_content", {"file_path": "main.tex", "section_title": "Methods"}),
        ("status_summary", {}),
    ],
)
def test_files_are_read_off_the_event_loop(bare_repo, monkeypatch, tool, args):
    run("list_files", {})
    real_open, threads = Path.open, []

    def spy(self, *args, **kwargs):
        if self.suffix == ".tex":
            threads.append(threading.current_thread())
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    assert not run(tool, args).startswith("Error")
    assert threads and threading.main_thread() not in threads


@pytest.mark.parametrize("unpushed", [True, False])
def test_ignored_file_is_stashed_before_overleaf_replaces_it(bare_repo, unpushed):
    tmp_path, _ = bare_repo
    run("list_files", {})
    if unpushed:
        run("create_file", {"file_path": "mine.tex", "content": "mine", "push": False})
    clone = Repo(tmp_path / "overleaf_cache" / PROJECT_ID)
    (Path(clone.git_dir) / "info" / "exclude").write_text("draft.tex\n")
    (Path(clone.working_dir) / "draft.tex").write_text("my draft")
    _collaborator_edits(tmp_path, "draft.tex", "theirs\n")
    git_ops._LAST_PULL.clear()
    result = run("read_file", {"file_path": "draft.tex"})
    assert "theirs" in result and "git stash" in result
    assert "my draft" in clone.git.stash("show", "-p", "--include-untracked")


def test_missing_email_is_filled_in(bare_repo, monkeypatch):
    """Git needs both, or replaying commits can fail."""
    tmp_path, _ = bare_repo
    real_reader = Repo.config_reader  # leave out the settings of whoever runs the tests
    monkeypatch.setattr(Repo, "config_reader", lambda self, *_: real_reader(self, "repository"))
    monkeypatch.delenv("OVERLEAF_GIT_AUTHOR_EMAIL", raising=False)
    clone = _cloned(tmp_path)
    clone.git.config("user.name", "Ada")
    clone.git.config("--unset", "user.email")
    git_ops._LAST_PULL.clear()
    run("list_files", {})
    assert clone.git.config("--local", "user.name") == "Ada"
    assert clone.git.config("--local", "user.email") == "mcp@overleaf.local"


def test_main_document_with_an_unusual_begin(bare_repo):
    text = "\\input{preamble}\n\\begin {document}\n\\section{Only}\n\\end {document}\n"
    run("rewrite_file", {"file_path": "main.tex", "content": text})
    result = run("status_summary", {})
    assert "Main document: main.tex" in result and "Only" in result


def test_cancelled_read_closes_its_file_before_the_lock_is_released(bare_repo, monkeypatch):
    run("list_files", {})
    real_open, opened, done = Path.open, threading.Event(), []

    def slow_open(self, *args, **kwargs):
        if self.name == "main.tex":
            opened.set()
            time.sleep(0.3)
            done.append(True)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_open)

    async def _run():
        call = asyncio.create_task(execute_tool("get_sections", {"file_path": "main.tex"}))
        assert await asyncio.to_thread(opened.wait, 20)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert done == [True]

    asyncio.run(_run())


def test_killed_write_leaves_the_old_file(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    path = Path(_cloned(tmp_path).working_dir) / "main.tex"
    before = path.read_bytes()

    class Killed(BaseException):
        """Like a kill, it skips the rollback."""

    def write_half(self, data):
        with self.open("wb") as file:
            file.write(data[: len(data) // 2])
        raise Killed

    monkeypatch.setattr(Path, "write_bytes", write_half)
    with pytest.raises(Killed):
        run("rewrite_file", {"file_path": "main.tex", "content": "new text"})
    assert path.read_bytes() == before


def test_paths_use_forward_slashes(bare_repo):
    run("delete_file", {"file_path": "main.tex"})
    text = "\\documentclass{article}"
    run("create_file", {"file_path": "chapters/a.tex", "content": text})
    assert "chapters/a.tex" in run("list_files", {})
    assert "Main document: chapters/a.tex" in run("status_summary", {})


def test_reads_share_the_lock_between_servers_but_not_with_an_edit(tmp_path):
    first, second = (os.open(tmp_path / "x.lock", os.O_RDWR | os.O_CREAT) for _ in range(2))
    try:
        assert git_ops._try_lock(first, shared=True)
        assert git_ops._try_lock(second, shared=True)
        git_ops._unlock(second)
        os.close(second)
        second = os.open(tmp_path / "x.lock", os.O_RDWR)
        assert not git_ops._try_lock(second, shared=False)
        git_ops._unlock(first)
        os.close(first)
        first = os.open(tmp_path / "x.lock", os.O_RDWR)
        assert git_ops._try_lock(second, shared=False)
        assert not git_ops._try_lock(first, shared=True)
        git_ops._unlock(second)
    finally:
        os.close(first)
        os.close(second)


def test_waiting_out_a_cancelled_call_is_not_a_busy_loop(monkeypatch):
    real_wait, waits = asyncio.wait, []

    async def wait(*args, **kwargs):
        waits.append(args)
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", wait)
    done = []

    async def step():
        await asyncio.sleep(0.3)
        done.append(True)

    async def _run():
        with anyio.move_on_after(0.05):  # this is how MCP cancels a call
            await git_ops.to_the_end(step())

    asyncio.run(_run())
    assert done == [True] and len(waits) <= 2


@pytest.mark.parametrize("conflict", [False, True])
def test_failed_call_still_says_where_unsaved_work_went(bare_repo, conflict):
    """The next call finds nothing left to report."""
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    if conflict:
        run("rewrite_file", {"file_path": "refs.bib", "content": "mine", "push": False})
    else:
        (Path(clone.working_dir) / "refs.bib").write_text("mine")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    with pytest.raises(RuntimeError, match="escapes repository root") as error:
        run("rewrite_file", {"file_path": "../x", "content": "x"})
    assert ("overleaf-mcp-unpushed-" if conflict else "git stash") in str(error.value)


def test_rejected_edit_that_cannot_be_undone_says_so(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    run("list_files", {})
    _before_push(monkeypatch, lambda: _collaborator_edits(tmp_path, "refs.bib", "theirs\n"))
    _fail_git(monkeypatch, "reset", "--keep")
    result = run("rewrite_file", {"file_path": "main.tex", "content": "x"})
    assert result.startswith("Error: Overleaf rejected the push, and undoing")
    assert "do not repeat it" in result and "index.lock" in result


def test_failed_save_that_cannot_put_local_work_back_says_so(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    (Path(clone.working_dir) / "refs.bib").write_text("my local work")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(IndexFile, "commit", fail)
    _fail_git(monkeypatch, "stash", "pop")
    with pytest.raises(RuntimeError, match=r"(?s)disk full.*git stash"):
        run("rewrite_file", {"file_path": "main.tex", "content": "x"})


def test_failed_refresh_that_cannot_put_local_work_back_says_so(bare_repo, monkeypatch):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    (Path(clone.working_dir) / "refs.bib").write_text("my local work")
    _collaborator_edits(tmp_path, "refs.bib", "theirs\n")
    git_ops._LAST_PULL.clear()

    def fail(repo):
        raise GitCommandError("merge", 1, b"something else")

    monkeypatch.setattr(git_ops, "_update", fail)
    _fail_git(monkeypatch, "stash", "pop")
    result = run("list_files", {})
    assert "something else" in result and "git stash" in result


@pytest.mark.parametrize("tool", ["sync_project", "push_pending"])
def test_replacing_a_damaged_clone_is_reported(bare_repo, tool):
    tmp_path, _ = bare_repo
    clone = _cloned(tmp_path)
    run("create_file", {"file_path": "mine.tex", "content": "mine", "push": False})
    (Path(clone.git_dir) / "HEAD").unlink()
    result = run(tool, {})
    assert "damaged" in result and f"{PROJECT_ID}.broken-" in result
    assert "damaged" not in run("list_files", {})
