"""Git operations, async plumbing, and per-project concurrency control.

This module owns everything that touches Git or the event loop:

  * ``ensure_repo`` — clone/pull with a TTL-based freshness cache
  * ``_run_blocking`` — funnel Git subprocess work off the asyncio loop
  * ``project_lock`` — per-project reader-writer lock, across servers too
  * ``acquire_project`` — async context manager that takes that lock and
    surfaces upstream failures as visible warnings on the tool response
  * ``ToolContext`` — the handle every tool branch uses to read the repo
    and attach warnings to its output
  * Path helpers (``get_repo_path``, ``validate_path``) and the Git user
    config helper (``config_git_user``)

No MCP protocol knowledge lives here — that stays in ``tools.py`` and
``server.py``.
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import hashlib
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import anyio
from git import GitCommandError, InvalidGitRepositoryError, Repo

from .config import ProjectConfig, TEMP_DIR

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Base URL for Overleaf's Git endpoint. Overridable via env primarily for
# testing (point at a local file:// bare repo) but also for self-hosted
# Overleaf deployments where the Git host differs from git.overleaf.com.
OVERLEAF_GIT_URL = os.environ.get("OVERLEAF_GIT_URL", "https://git.overleaf.com")

# Performance / stability knobs (all env-overridable)
#
# OVERLEAF_PULL_TTL: seconds within which a successful pull is considered
#   fresh enough to skip on subsequent reads. Write tools always pass
#   force_pull=True and bypass this cache.
# OVERLEAF_GIT_TIMEOUT: hard upper bound (seconds) on any blocking Git
#   operation. Protects the stdio reader from hanging on a network
#   black-hole.
# OVERLEAF_SHALLOW_CLONE: when "1", new clones use --depth=N shallow
#   fetch. Trades history depth for download size — a huge win on
#   multi-GB projects, breaks deep `list_history` queries. Off by default.
# OVERLEAF_SHALLOW_DEPTH: depth for shallow clones (default 1). Ignored
#   when OVERLEAF_SHALLOW_CLONE is off.
_DEFAULT_PULL_TTL = 30.0
_DEFAULT_GIT_TIMEOUT = 60.0
_DEFAULT_SHALLOW_DEPTH = 1

# How a tool's text starts when the call failed.
ERROR_PREFIXES = ("Error:", "Error syncing:", "Error getting diff:")

# One-shot retry on transient pull failures. The delay range is module-level
# so tests can monkeypatch it to (0, 0) and run instantly. In production,
# 0.5–1.5s gives the upstream a chance to recover from a hiccup without
# hammering it on a sustained outage. Range is intentionally narrow — agentic
# tool loops are interactive; long delays are worse than a fast stale-fallback.
_RETRY_DELAY_RANGE: tuple[float, float] = (0.5, 1.5)

# Pattern matchers for "transient" failures (worth one retry) vs "permanent"
# failures (no retry — auth/ref mistakes won't fix themselves). Matching is
# substring-on-stderr; we err on the side of NOT retrying when uncertain so
# we never waste a round-trip on a clearly-broken request.
_TRANSIENT_PATTERNS = re.compile(
    r"(early EOF"
    r"|connection reset"
    r"|broken pipe"
    r"|could not resolve host"
    r"|temporary failure in name resolution"
    r"|operation timed out"
    r"|timed out"
    r"|HTTP 5\d{2}"
    r"|hung up unexpectedly"
    r"|gnutls_handshake.*failed"
    r"|ssl.*handshake.*failed)",
    re.IGNORECASE,
)


def _is_transient_pull_error(message: str) -> bool:
    """Classify a pull error message as worth one retry.

    True = transient (network blip, upstream 5xx) — retry once.
    False = permanent (bad auth, bad ref, bad permissions) — fail fast.
    """
    return bool(_TRANSIENT_PATTERNS.search(message))


# Subprocess-level backstop for the asyncio timeout ceiling in
# _run_blocking. If Git can't sustain LIMIT bytes/sec for TIME seconds,
# it aborts — which is what lets the timed-out thread actually exit.
os.environ.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1000")
os.environ.setdefault("GIT_HTTP_LOW_SPEED_TIME", "30")

# Send the token with the first request. By default Git asks without it, gets a
# 401 and asks again: an extra round trip on every clone, pull and push.
# Git older than 2.46 ignores the setting.
if OVERLEAF_GIT_URL.startswith("https://") and "GIT_CONFIG_COUNT" not in os.environ:
    os.environ["GIT_CONFIG_COUNT"] = "1"
    os.environ["GIT_CONFIG_KEY_0"] = f"http.{OVERLEAF_GIT_URL}.proactiveAuth"
    os.environ["GIT_CONFIG_VALUE_0"] = "basic"


class StaleRepoWarning(Exception):
    """Signal that we couldn't refresh from upstream but have a local snapshot.

    ``acquire_project`` catches this, serves the tool's response against
    the stale local copy, and appends a visible ``⚠ could not refresh``
    line so callers aren't misled into thinking they have live data.
    """


class LocalChangesStashed(StaleRepoWarning):
    """The refresh worked, but uncommitted changes had to be stashed for it."""


class _TransientPullError(Exception):
    """Internal signal: pull failed transiently, one retry is advised.

    Distinguishes "retry-worthy network blip" from the permanent
    :class:`StaleRepoWarning` path. Raised by ``ensure_repo(..., _retry_sync=False)``
    so ``acquire_project`` can orchestrate the retry with an *async* sleep
    outside the writer lock, rather than letting a ``time.sleep`` inside
    the worker thread hold the exclusive lock against every concurrent tool.
    """


# Redacts ``user:password@`` or ``user@`` from http(s) URLs embedded in
# strings. Git remote URLs carry the auth token as HTTPS Basic
# (``https://git:TOKEN@host/...``), and ``GitCommandError.stderr`` often
# echoes the URL verbatim. Without redaction that text flows into log
# lines, the stale-repo warning attached to tool output, and the
# structured envelope — any of which may be captured by end users or
# shipped to observability pipelines. The replacement leaves the scheme
# and host intact so the message stays diagnostic.
_URL_USERINFO_PATTERN = re.compile(r"(https?://)[^/\s@]+@")


def _redact_url(msg: str) -> str:
    """Strip userinfo (``user:password@``) from HTTP(S) URLs in *msg*.

    Safe to call on any string — returns *msg* unchanged if no matches
    are found. Used at every boundary where a :class:`GitCommandError`
    message crosses into logs, exceptions, or tool output.
    """
    return _URL_USERINFO_PATTERN.sub(r"\1<redacted>@", msg)


# Module-level state. Process-local, no cross-invocation persistence.
#
# _LAST_PULL:        (project_id, token_hash) -> monotonic timestamp of last
#                    successful pull. v2 widened the key from project_id alone
#                    to also incorporate a 16-hex-char prefix of the token's
#                    SHA-256 hash. Today (single-client stdio) this changes
#                    nothing. Tomorrow (HTTP transport multiplexing clients),
#                    it ensures client A's freshness flag can't suppress a
#                    needed pull for client B holding a different token —
#                    they may legitimately see different repository state
#                    (e.g. one revoked/rotated, one not).
#
# _PROJECT_RWLOCKS:  project_id -> _RWLock. Serializes concurrent tool calls
#                    against the same local clone with reader-writer semantics:
#                    readers (read tools) run concurrently; writers (write
#                    tools + the refresh phase) get exclusive access. Without
#                    the writer side, parallel writers would race on
#                    GitPython's non-thread-safe index. Without the reader
#                    side, every read tool would queue behind every other —
#                    the v1 design that v2 is loosening here. Lazily
#                    initialized in _rwlock_for(); never cleared — lock
#                    objects are cheap and projects don't churn in practice.
#                    NOTE: keyed by project_id alone, not (project_id, token).
#                    The lock protects the on-disk clone, which is shared by
#                    every client of that project regardless of auth.
_LAST_PULL: dict[tuple[str, str], float] = {}
_PROJECT_RWLOCKS: dict[str, _RWLock] = {}


def _pull_cache_key(project: ProjectConfig) -> tuple[str, str]:
    """Return the (project_id, token_hash) key used by _LAST_PULL.

    Token hash is the first 16 hex chars of SHA-256(token) — collision
    space of 2^64 is more than enough for the realistic project-count
    scale, and we never store the raw token for cache purposes.
    """
    token_hash = hashlib.sha256(project.git_token.encode()).hexdigest()[:16]
    return (project.project_id, token_hash)


def _is_fresh(cache_key: tuple[str, str]) -> bool:
    """Whether the last successful pull is recent enough to skip the network."""
    last = _LAST_PULL.get(cache_key)
    # Missing key ⇒ infinitely stale (never pulled). Using a 0.0 sentinel would
    # make "never pulled" look like "pulled at monotonic t=0", which on a fresh
    # process with a young monotonic clock (e.g. freshly-booted CI runner where
    # time.monotonic() < TTL) causes the first pull to be silently suppressed.
    return last is not None and (time.monotonic() - last) < _pull_ttl()


class _RWLock:
    """Async reader-writer lock with writer priority.

    Readers acquire shared access via :meth:`shared`; writers acquire
    exclusive access via :meth:`exclusive`. Writer priority means a pending
    writer blocks new readers, which prevents reader starvation under
    sustained read load.

    Why not ``asyncio.Lock``? A plain Lock serializes everything. For
    overleaf_mcp's read-heavy agent workload, that's wasteful — concurrent
    ``read_file`` / ``list_files`` / ``get_sections`` tools touch only the
    working tree, never mutate ``.git``, and can safely run in parallel.
    The writer side preserves the v1 invariant that pulls/commits/pushes
    serialize against everything else (GitPython is not thread-safe).
    """

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._writers_pending = 0

    @asynccontextmanager
    async def shared(self) -> AsyncIterator[None]:
        """Acquire shared (reader) access. Multiple holders allowed."""
        async with self._cond:
            # Writer-priority: a pending writer blocks new readers.
            while self._writer or self._writers_pending > 0:
                await self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            async with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    # Wake any pending writer (or other waiters).
                    self._cond.notify_all()

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """Acquire exclusive (writer) access. Excludes all other holders."""
        async with self._cond:
            self._writers_pending += 1
            try:
                while self._readers > 0 or self._writer:
                    await self._cond.wait()
                self._writer = True
            finally:
                self._writers_pending -= 1
                # If cancelled here, readers that queued behind this writer must go on.
                self._cond.notify_all()
        try:
            yield
        finally:
            async with self._cond:
                self._writer = False
                self._cond.notify_all()


def _rwlock_for(project_id: str) -> _RWLock:
    """Return the per-project RW lock, creating it on first access."""
    lock = _PROJECT_RWLOCKS.get(project_id)
    if lock is None:
        lock = _RWLock()
        _PROJECT_RWLOCKS[project_id] = lock
    return lock


def _try_lock(fd: int, *, shared: bool) -> bool:
    """Try to lock an open file against other processes. The OS frees it if we die."""
    if sys.platform == "win32":
        # msvcrt.locking() has no shared locks. Flags: 1 = don't wait, 2 = exclusive.
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
        overlapped = ctypes.create_string_buffer(32)  # an empty OVERLAPPED: lock from byte 0
        flags = 1 if shared else 1 | 2
        if not ctypes.windll.kernel32.LockFileEx(handle, flags, 0, 1, 0, overlapped):
            return False
    else:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError as e:  # some network drives can't lock; work as a single server would
            logger.warning("no lock against other servers: %s", e)
    return True


def _unlock(fd: int) -> None:
    """Release :func:`_try_lock` at once; Windows may delay it after a close."""
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@asynccontextmanager
async def project_lock(project_id: str, *, shared: bool = False) -> AsyncIterator[None]:
    """Lock a project's clone within this server, then against other servers.

    Every Claude session starts its own server, and they all use the same clones.
    """
    rwlock = _rwlock_for(project_id)
    async with rwlock.shared() if shared else rwlock.exclusive():
        # Beside the clone, which may not exist yet. Project IDs contain no dots.
        path = get_repo_path(project_id).with_name(f"{project_id}.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            # One call can use the network three times: fetch, push, clone.
            deadline = time.monotonic() + 3 * _git_timeout()
            # Polled, because a blocking wait in a thread can't be cancelled.
            while not _try_lock(fd, shared=shared):
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"Another overleaf-mcp server is still using project '{project_id}'. "
                        "Nothing was changed; try again."
                    )
                await asyncio.sleep(0.02)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)


def _pull_ttl() -> float:
    """Resolve the pull TTL from env at call time (allows test monkeypatching)."""
    try:
        return float(os.environ.get("OVERLEAF_PULL_TTL", _DEFAULT_PULL_TTL))
    except ValueError:
        return _DEFAULT_PULL_TTL


def _git_timeout() -> float:
    """Resolve the hard Git-op timeout from env at call time."""
    try:
        return float(os.environ.get("OVERLEAF_GIT_TIMEOUT", _DEFAULT_GIT_TIMEOUT))
    except ValueError:
        return _DEFAULT_GIT_TIMEOUT


def _shallow_clone_kwargs() -> dict[str, Any]:
    """Return extra kwargs for ``Repo.clone_from`` when shallow mode is on.

    Shallow clones (``--depth=N``) download only the N most recent commits
    rather than the full history. For multi-GB Overleaf projects this is
    the difference between a 30-second and a 30-minute cold start, at the
    cost of breaking ``git log`` beyond the shallow boundary — meaning
    ``list_history`` caps out at ``OVERLEAF_SHALLOW_DEPTH`` commits and
    ``get_diff`` against older refs fails. Off by default for correctness.
    """
    if os.environ.get("OVERLEAF_SHALLOW_CLONE") != "1":
        return {}
    try:
        depth = max(1, int(os.environ.get("OVERLEAF_SHALLOW_DEPTH", _DEFAULT_SHALLOW_DEPTH)))
    except ValueError:
        depth = _DEFAULT_SHALLOW_DEPTH
    return {"depth": depth}


def get_repo_path(project_id: str) -> Path:
    """Get the local repository path for a project.

    Tools accept ``project_id`` from the model. A path here ('../x', '/x') would
    open an unrelated repo and point its origin at Overleaf, token included.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", project_id):
        raise ValueError(
            f"Invalid project ID '{project_id}': use the ID from the project URL "
            "(letters, digits, '-' and '_')"
        )
    return Path(TEMP_DIR) / project_id


def _build_git_url(project: ProjectConfig) -> str:
    """Build the authenticated Git remote URL for a project.

    Reads ``OVERLEAF_GIT_URL`` at call time (not import time) so tests can
    monkeypatch the module constant. For ``https://...`` URLs we embed the
    token as HTTPS Basic auth (``https://git:TOKEN@host/project_id``);
    for ``file://...`` URLs (test fixtures) the credentials are simply
    appended to the path without auth syntax.
    """
    base = OVERLEAF_GIT_URL
    if base.startswith("https://"):
        host = base[len("https://") :]
        return f"https://git:{project.git_token}@{host}/{project.project_id}"
    # file:// and other schemes — auth is meaningless, just append project id.
    return f"{base.rstrip('/')}/{project.project_id}"


def validate_path(base_path: Path, target_path: str) -> Path:
    """Validate that target path stays in the working tree, outside ``.git``.

    ``.git/config`` holds the auth token and can name commands Git will run.
    """
    base = base_path.resolve()
    resolved = (base / target_path).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"Path '{target_path}' escapes repository root")
    # lower(): '.GIT' is the same directory on macOS and Windows.
    if ".git" in (part.lower() for part in resolved.relative_to(base).parts):
        raise ValueError(f"Path '{target_path}' is inside Git metadata")
    # macOS and Windows also open 'Main.tex' as 'main.tex'; Git and Overleaf don't.
    current = base
    for part in Path(os.path.relpath(base / target_path, base)).parts:
        if part != ".." and (current / part).exists():
            names = os.listdir(current)
            if part not in names:
                similar = [n for n in names if n.lower() == part.lower()]
                hint = (
                    f"did you mean '{similar[0]}'?" if similar else "use the name from list_files"
                )
                raise ValueError(f"Path '{target_path}' not found; {hint}")
        current /= part
    return resolved


# Local Git steps hold their lock files for milliseconds.
_DEAD_LOCK_SECONDS = 60.0


def _open_repo(repo_path: Path) -> Repo:
    """Open a clone for refreshing. Callers must hold the exclusive lock.

    Clears what a killed server leaves behind: Git's lock files, which make every
    later write fail, and an unfinished :func:`_replay_unpushed`, which leaves
    HEAD detached and makes every later pull fail.
    """
    repo = Repo(repo_path)
    git_dir = repo_path / ".git"
    for lock in (*git_dir.glob("*.lock"), *(git_dir / "refs").rglob("*.lock")):
        with suppress(FileNotFoundError):
            if time.time() - lock.stat().st_mtime > _DEAD_LOCK_SECONDS:
                logger.warning("removing leftover %s in %s", lock.name, repo_path.name)
                lock.unlink()
    if any((git_dir / d).exists() for d in ("rebase-merge", "rebase-apply")):
        logger.warning("aborting an interrupted replay in %s", repo_path.name)
        try:
            repo.git.rebase("--abort")
        except GitCommandError as e:
            raise StaleRepoWarning(_redact_url(str(e).strip())) from e
    return repo


def _prepare(project: ProjectConfig) -> tuple[Repo | None, str]:
    """Open the clone ready for a fetch, or return None if there is none to use.

    Also returns a note if there was one, but it was damaged and had to be set aside.
    """
    repo_path = get_repo_path(project.project_id)
    if not repo_path.exists():
        return None, ""
    try:
        repo = _open_repo(repo_path)
    except InvalidGitRepositoryError:
        aside = repo_path.with_name(f"{repo_path.name}.broken-{time.time_ns()}")
        logger.warning("clone %s is not a Git repository; moved to %s", repo_path, aside.name)
        # Ends the Git processes of earlier calls: Windows can't rename a folder in use.
        gc.collect()
        repo_path.rename(aside)
        if not any(aside.iterdir()):
            return None, ""
        return None, (
            f"the local copy was damaged, so it was moved to {aside} and downloaded again. "
            "Edits that were not pushed are only there"
        )
    # Belt-and-braces for clones predating this change: stamp on every open.
    # Writes nothing if user.name and user.email are already set.
    config_git_user(repo)
    git_url = _build_git_url(project)
    if repo.remotes.origin.url != git_url:
        repo.remotes.origin.set_url(git_url)
    return repo, ""


def _still_cloning(project_id: str) -> str:
    return (
        f"Project '{project_id}' is still being downloaded for the first time. "
        "This continues in the background; try again in a few minutes."
    )


def _clone(git_url: str, repo_path: Path) -> Repo:
    """Clone into a temporary folder and rename it, so a half clone is never used.

    A clone that times out goes on without the project lock. Its own lock keeps
    retries from starting a second download or removing the folder of the first.
    """
    parent, name = repo_path.parent, repo_path.name
    parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(parent / f"{name}.clone.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd, shared=False):
            raise asyncio.TimeoutError(_still_cloning(name))
        try:
            if repo_path.exists():  # that clone finished just now
                return Repo(repo_path)
            for leftover in parent.glob(f".{name}.cloning-*"):  # its server was killed
                shutil.rmtree(leftover, ignore_errors=True)
            temporary = Path(tempfile.mkdtemp(prefix=f".{name}.cloning-", dir=parent))
            try:
                repo = Repo.clone_from(git_url, temporary, **_shallow_clone_kwargs())
                config_git_user(repo)
                repo.close()  # Windows can't rename a folder with open files
                temporary.rename(repo_path)
            finally:
                shutil.rmtree(temporary, ignore_errors=True)
            return Repo(repo_path)
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _at_upstream(repo: Repo) -> bool:
    """Whether HEAD is the last fetched commit. Reads files only, starts no process."""
    if repo.head.is_detached:
        return False
    upstream = repo.active_branch.tracking_branch()
    if upstream is None:
        return False
    return repo.head.dereference_recursive(repo, "HEAD") == upstream.dereference_recursive(
        repo, upstream.path
    )


def _integrate(project: ProjectConfig, repo: Repo, fetched_at: float) -> Repo:
    """Move the clone to what the last fetch brought in."""
    stashed = ""
    if not _at_upstream(repo):
        try:
            _update(repo)
        except GitCommandError:
            stashed = _stash_leftovers(repo)
            try:
                _update(repo)  # even if nothing was stashed: unstaging may have been enough
            except GitCommandError as final:  # something else is wrong, so put them back
                reason = _redact_url(str(final).strip())
                if stashed:
                    try:
                        repo.git.stash("pop", "--index")
                    except GitCommandError:
                        reason += f". Also, {stashed}"
                raise StaleRepoWarning(reason) from final
            except StaleRepoWarning as w:
                raise StaleRepoWarning(f"{w}. Also, {stashed}" if stashed else str(w)) from w
    _LAST_PULL[_pull_cache_key(project)] = fetched_at
    if stashed:
        raise LocalChangesStashed(stashed)
    return repo


def _update(repo: Repo) -> None:
    """Fast-forward, or replay unpushed commits if that can't be done."""
    try:
        # An automatic stash can end in conflict markers without an error.
        repo.git.merge("--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{upstream}")
    except GitCommandError as e:
        # A rebase has no such option: it would overwrite ignored files.
        if "Not possible to fast-forward" not in str(e) or _untracked_in_the_way(repo):
            raise
        _replay_unpushed(repo)


def _stash_leftovers(repo: Repo) -> str:
    """Stash uncommitted changes and untracked files that block an update.

    Returns a note, or "" if there was nothing to stash.

    A server killed between writing and committing leaves them. No tool can
    discard them, so the project would never refresh again.
    """
    try:
        return _stash(repo, _uncommitted(repo) + _untracked_in_the_way(repo))
    except GitCommandError as e:
        raise StaleRepoWarning(_redact_url(str(e).strip())) from e


def _untracked_in_the_way(repo: Repo) -> list[str]:
    """Return untracked files, ignored ones too, that block what the last fetch brought in.

    One does only if Overleaf has the same path, or a file where it has a
    folder, or the reverse.
    """
    incoming = repo.git.diff("--name-only", "-z", "HEAD...@{upstream}").split("\0")
    return [
        path
        for path in repo.git.ls_files("--others", "-z").split("\0")
        if path
        and any(f"{path}/".startswith(f"{i}/") or i.startswith(f"{path}/") for i in incoming if i)
    ]


def _uncommitted(repo: Repo) -> list[str]:
    """Return the changed tracked files, after unstaging everything.

    ``git stash`` fails on a file that is staged but unchanged on disk. Only a
    rollback that was cut short leaves one, so its staged text is not kept.
    """
    repo.git.reset("--quiet")
    return [path for path in repo.git.diff("--name-only", "-z", "HEAD").split("\0") if path]


def _stash(repo: Repo, paths: list[str]) -> str:
    """Move uncommitted changes to these files to ``git stash`` and return a note about it."""
    if not paths:
        return ""
    # Literal: a file name may contain Git's wildcard characters. --all: also if ignored.
    repo.git(literal_pathspecs=True).stash(
        "push", "--all", "--message", "overleaf-mcp leftovers", "--", *paths
    )
    logger.warning("stashed uncommitted changes in %s: %s", repo.working_dir, ", ".join(paths))
    return (
        "uncommitted changes in the local copy were in the way, so they were moved to "
        f"'git stash' in {repo.working_dir}. They are NOT on Overleaf"
    )


def _replay_unpushed(repo: Repo) -> None:
    """Put unpushed commits on top of what the last fetch brought in.

    Commits stay unpushed after ``push=False`` or a failed push. Once Overleaf
    also moves on, a plain pull fails, and so does every pull and push after it.
    If the replay conflicts, the commits are kept on a branch instead.
    """
    try:
        # Signing could prompt and hang. Without --reapply-cherry-picks, Git drops a commit
        # if someone made the same change on Overleaf, even if it was reverted there.
        repo.git.rebase("--no-gpg-sign", "--no-autostash", "--reapply-cherry-picks", "@{upstream}")
    except GitCommandError:
        conflicted = repo.git.diff("--name-only", "--diff-filter=U")
        with suppress(GitCommandError):  # it never started, e.g. uncommitted changes
            repo.git.rebase("--abort")
        if not conflicted:
            raise
        branch = f"overleaf-mcp-unpushed-{repo.head.commit.hexsha[:8]}"
        repo.git.branch("--force", branch)
        repo.git.reset("--keep", "@{upstream}")
        raise StaleRepoWarning(
            "unpushed local commits conflict with changes made on Overleaf. The project "
            f"now matches Overleaf; those commits are NOT on it, but are kept on local branch "
            f"'{branch}' (see get_diff from_ref='HEAD' to_ref='{branch}')"
        ) from None


def ensure_repo(
    project: ProjectConfig,
    *,
    force_pull: bool = False,
    _retry_sync: bool = True,
    _fetch_only: bool = False,
) -> Repo:
    """Ensure the repository is cloned and acceptably fresh.

    * First call for a project: full clone (no TTL bypass possible).
    * Subsequent calls: pull only if the last successful pull is older than
      ``OVERLEAF_PULL_TTL`` seconds, OR if ``force_pull=True``. Write tools
      must pass ``force_pull=True`` so a commit is never based on stale state.
    * Pull failures on an existing clone are raised as ``StaleRepoWarning``
      (permanent) or :class:`_TransientPullError` (one retry advised) —
      caller decides whether to serve stale data with a warning or abort.
    * ``_fetch_only`` changes nothing in an existing clone but what Git fetched:
      :func:`refresh_repo` does the rest, before and after the part that may time out.

    The ``_retry_sync`` kwarg controls whether the one-shot transient retry
    runs inline (default, ``time.sleep`` in the same thread) or is deferred
    to the caller via :class:`_TransientPullError`. ``acquire_project`` uses
    ``_retry_sync=False`` so the retry sleep happens at the asyncio level
    with the writer lock released — see that function for the rationale.

    NOTE: Callers must hold the per-project lock (see ``acquire_project``)
    when calling this. Without the lock, two concurrent callers can both
    pass the TTL check and race on GitPython's non-thread-safe index.

    All user-visible messages (log lines, ``StaleRepoWarning`` payload,
    ``_TransientPullError`` payload) are URL-redacted via :func:`_redact_url`
    so the Basic-auth token embedded in the remote URL never leaks.
    """
    repo_path = get_repo_path(project.project_id)
    git_url = _build_git_url(project)
    cache_key = _pull_cache_key(project)

    if not _fetch_only:
        repo, _ = _prepare(project)
    elif repo_path.exists():
        repo = Repo(repo_path)
    else:
        repo = None

    if repo is None:
        # Cold start — no way to avoid the network. Clone synchronously.
        clone_kwargs = _shallow_clone_kwargs()
        if clone_kwargs:
            logger.info(
                "cloning project %s (cold start, shallow depth=%s)",
                project.project_id,
                clone_kwargs["depth"],
            )
        else:
            logger.info("cloning project %s (cold start)", project.project_id)
        repo = _clone(git_url, repo_path)
        _LAST_PULL[cache_key] = time.monotonic()
        return repo

    origin = repo.remotes.origin
    now = time.monotonic()
    last = _LAST_PULL.get(cache_key)
    age = (now - last) if last is not None else float("inf")
    if not force_pull and _is_fresh(cache_key):
        # Within TTL window — skip the network entirely.
        logger.debug(
            "pull suppressed by TTL (age=%.1fs, ttl=%.1fs, project=%s)",
            age,
            _pull_ttl(),
            project.project_id,
        )
        return repo

    logger.debug(
        "pulling project %s (force=%s, age=%.1fs)",
        project.project_id,
        force_pull,
        age,
    )
    try:
        origin.fetch()
    except GitCommandError as e:
        raw_msg = str(e).strip()
        redacted_msg = _redact_url(raw_msg)
        # Transient vs permanent: classify on the raw text (patterns don't
        # care about the redaction), surface only the redacted text.
        if _is_transient_pull_error(raw_msg):
            if not _retry_sync:
                # Caller (acquire_project) will handle the retry with an
                # async sleep outside the writer lock.
                raise _TransientPullError(redacted_msg) from e
            # Inline sync retry — kept for direct callers (tests,
            # sync_project) that aren't in the async-lock path.
            # Bandit B311 rationale: jitter for retry backoff, not a security
            # primitive. random.uniform is used purely to de-synchronize retries
            # across concurrent callers (avoid thundering-herd on a recovering
            # Overleaf endpoint). No cryptographic property is required.
            delay = random.uniform(*_RETRY_DELAY_RANGE)  # nosec B311
            logger.info(
                "pull failed transiently for %s (retry in %.2fs): %s",
                project.project_id,
                delay,
                redacted_msg,
            )
            time.sleep(delay)
            try:
                origin.fetch()
            except GitCommandError as retry_e:
                retry_redacted = _redact_url(str(retry_e).strip())
                logger.warning(
                    "pull failed twice for %s (giving up): %s",
                    project.project_id,
                    retry_redacted,
                )
                raise StaleRepoWarning(retry_redacted) from retry_e
        else:
            # Caller gets the local snapshot with a warning attached.
            logger.warning("pull failed for %s: %s", project.project_id, redacted_msg)
            raise StaleRepoWarning(redacted_msg) from e
    return repo if _fetch_only else _integrate(project, repo, now)


async def refresh_repo(project: ProjectConfig, *, force_pull: bool) -> Repo:
    """Run :func:`ensure_repo` in steps: repair the clone, fetch, then move the clone.

    Only the fetch may time out. A timed-out thread is abandoned, not stopped, and
    would go on changing the clone after the lock is released.
    """
    repo, note = await run_local(_prepare, project)
    if repo and not force_pull and _is_fresh(_pull_cache_key(project)):
        return repo
    fetched_at = time.monotonic()
    repo = await _run_blocking(
        ensure_repo, project, force_pull=True, _retry_sync=False, _fetch_only=True
    )
    repo = await run_local(_integrate, project, repo, fetched_at)
    if note:
        raise LocalChangesStashed(note)
    return repo


async def run_local(fn: Callable[..., _T], *args: Any) -> _T:
    """Run a blocking local step in a thread, always to the end and without a timeout."""
    return await to_the_end(asyncio.to_thread(fn, *args))


async def to_the_end(step: Coroutine[Any, Any, _T]) -> _T:
    """Await *step*; if the client cancels the call, the cancellation waits for it.

    The caller's lock must not be released while the step still works.
    """
    work = asyncio.ensure_future(step)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            # Unshielded, a cancelled anyio scope cancels every wait at once: a busy loop.
            with suppress(asyncio.CancelledError), anyio.CancelScope(shield=True):
                await asyncio.wait({work})
        raise


async def _run_blocking(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Run a blocking callable off the event loop with a hard timeout.

    Every Git/subprocess op goes through here. The ``asyncio.to_thread``
    keeps the stdio reader responsive while the op runs; the ``wait_for``
    ceiling ensures a wedged Git process can't stall *the caller* forever.

    SUBPROCESS LIFETIME CAVEAT: ``asyncio.wait_for`` bounds caller latency
    but NOT the underlying OS thread or any subprocess it spawned. When the
    timeout fires, the coroutine raises ``asyncio.TimeoutError`` but the
    thread running the blocking function keeps executing until it exits on
    its own. For Git operations this is bounded separately by the
    ``GIT_HTTP_LOW_SPEED_TIME`` / ``GIT_HTTP_LOW_SPEED_LIMIT`` env vars
    (set to 30s / 1000 B/s at import time), which cause the git child
    process to self-abort on a wedged connection. Without that backstop,
    a black-holed TCP connection would leak a thread per timed-out call.
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(fn, *args, **kwargs),
            timeout=_git_timeout(),
        )
    except asyncio.TimeoutError as e:
        logger.warning(
            "blocking op %s exceeded %ss ceiling — underlying thread may "
            "still be running until GIT_HTTP_LOW_SPEED_TIME expires",
            getattr(fn, "__qualname__", repr(fn)),
            _git_timeout(),
        )
        if str(e):  # fn's own message, e.g. from _clone
            raise
        raise asyncio.TimeoutError(
            f"Git did not finish within {_git_timeout():g} s (OVERLEAF_GIT_TIMEOUT)"
        ) from None


@dataclass
class ToolContext:
    """Bundle passed to every tool branch.

    Attributes:
        repo: The prepared ``git.Repo`` handle.
        warnings: Any soft-failure warnings (e.g. stale-repo) to append to
            the tool's response via :meth:`wrap`.

    Usage pattern in every tool branch::

        async with acquire_project(project, force_pull=False) as ctx:
            # ctx.repo is ready; the per-project lock is held for the
            # duration of the `async with` block.
            ...
            return ctx.wrap("tool result string")
    """

    repo: Repo
    warnings: list[str] = field(default_factory=list)

    def wrap(self, result: str) -> str:
        """Format the tool response: human text + warnings + optional envelope.

        Layout:
            <human-readable result>
            <blank line>
            <warnings (one per line, if any)>
            <blank line>
            <mcp-envelope>{"ok":bool,"warnings":[...]}</mcp-envelope>  (opt-in)

        The JSON envelope is only appended when ``OVERLEAF_STRUCTURED=1`` is
        set, so existing clients consuming plain text are unaffected. Agentic
        clients can opt in and grep the envelope block for a reliable parse
        target. ``ok`` is ``True`` when no warnings and no error prefix;
        it's a heuristic but a practically useful one for "did this succeed?"
        """
        out = result
        if self.warnings:
            out += "\n\n" + "\n".join(self.warnings)
        return add_envelope(out, self.warnings)


def add_envelope(text: str, warnings: list[str], *, failed: bool = False) -> str:
    """Append the JSON envelope described in :meth:`ToolContext.wrap`, if it is on."""
    if os.environ.get("OVERLEAF_STRUCTURED") != "1":
        return text
    ok = not (failed or text.startswith(ERROR_PREFIXES) or warnings)
    envelope = json.dumps({"ok": ok, "warnings": warnings})
    return f"{text}\n\n<mcp-envelope>{envelope}</mcp-envelope>"


async def _refresh_once(
    project: ProjectConfig, *, force_pull: bool
) -> tuple[Repo | None, list[str], bool, str | None]:
    """Single refresh attempt in a worker thread.

    Returns ``(repo, warnings, stale, transient_msg)``:
      * ``transient_msg`` non-``None`` → caller should retry (lock must
        be released first so the sleep doesn't starve concurrent tools);
        ``repo`` is ``None`` in this case.
      * ``stale=True`` → pull didn't complete (permanent failure OR
        ``OVERLEAF_GIT_TIMEOUT`` ceiling hit); ``repo`` is the local
        snapshot, ``warnings`` includes the user-facing refresh-failed
        line. Caller gets to serve a response against the last-known
        good state rather than bubbling an exception to the user.
      * Otherwise → happy path, fresh ``repo`` with no warnings.

    Raises :class:`asyncio.TimeoutError` **only** when the git op times
    out AND there is no local snapshot to fall back to (cold-start
    timeout). The hot-path timeout is absorbed into the stale-fallback
    branch so a wedged network never turns a read tool into an
    unhandled exception.
    """
    try:
        repo = await refresh_repo(project, force_pull=force_pull)
        return repo, [], False, None
    except _TransientPullError as te:
        return None, [], False, str(te).strip()
    except LocalChangesStashed as w:
        return Repo(get_repo_path(project.project_id)), [f"⚠ {w}"], False, None
    except StaleRepoWarning as w:
        # ensure_repo already redacted the message; no double-redact needed.
        msg = str(w).strip()
        logger.info("serving stale snapshot for %s: %s", project.project_id, msg)
        repo = Repo(get_repo_path(project.project_id))
        return repo, [f"⚠ could not refresh from Overleaf: {msg}"], True, None
    except asyncio.TimeoutError:
        # Git op exceeded OVERLEAF_GIT_TIMEOUT. Parallel to the
        # StaleRepoWarning branch — we can't refresh, but we can serve
        # the local snapshot with a user-visible warning so the caller
        # isn't left with an unhandled exception. Cold-start case (no
        # local clone) has nothing to serve; re-raise so the tool call
        # fails cleanly with the timeout it was.
        timeout_s = _git_timeout()
        repo_path = get_repo_path(project.project_id)
        if not repo_path.exists():
            logger.warning(
                "cold-start clone for %s timed out after %.1fs; no local snapshot available",
                project.project_id,
                timeout_s,
            )
            raise asyncio.TimeoutError(_still_cloning(project.project_id)) from None
        logger.warning(
            "pull for %s timed out after %.1fs; serving local snapshot",
            project.project_id,
            timeout_s,
        )
        repo = Repo(repo_path)
        warning = f"⚠ could not refresh from Overleaf: pull timed out after {timeout_s:.1f}s"
        return repo, [warning], True, None


def _emit_timing_log(project: ProjectConfig, mode: str, elapsed_ms: float, stale: bool) -> None:
    """Emit the ``OVERLEAF_TIMING=1`` log line as JSON.

    Format (stable interface — see docs/API.md#observability):
        acquire_project {"project":"<id>","mode":"read|write","elapsed_ms":N.N,"stale":bool}

    JSON keeps the line parseable by downstream log pipelines without
    regex gymnastics. The ``acquire_project`` prefix is preserved so
    existing greps still locate the line.
    """
    # TODO(1.2.0 / HTTP transport): include the tool name in this payload.
    # Under stdio each MCP call flows through acquire_project exactly once,
    # so elapsed_ms is already effectively per-tool — the caller correlates
    # against the immediately preceding tool invocation. Once HTTP
    # multiplexes clients, concurrent calls against the same project become
    # indistinguishable by `mode` alone; add a `tool` field then.
    payload = {
        "project": project.project_id,
        "mode": mode,
        "elapsed_ms": round(elapsed_ms, 1),
        "stale": stale,
    }
    logger.info("acquire_project %s", json.dumps(payload))


@asynccontextmanager
async def acquire_project(
    project: ProjectConfig,
    *,
    force_pull: bool = False,
    mode: Literal["read", "write"] = "read",
) -> AsyncIterator[ToolContext]:
    """Acquire per-project RW lock, prepare the repo, yield a ``ToolContext``.

    This is the single entry point for every tool branch. Design:

      Fast path (read mode, last pull within the TTL): shared lock only.
      Nothing to refresh, so the read never waits for other readers.

      Phase 1 (refresh, exclusive): runs :func:`ensure_repo` under the
      writer lock. Holding exclusive here serializes concurrent pulls
      against the same project — necessary because two parallel pulls
      race on ``.git/HEAD`` and ``.git/index``. On
      :class:`StaleRepoWarning` the local snapshot is served with a
      visible warning attached.

      Retry (transient pull failure): the writer lock is **released**
      before the backoff sleep and re-acquired for the second attempt,
      so a 0.5–1.5 s hiccup doesn't block every other tool call against
      the same project. This is why ``ensure_repo`` is invoked with
      ``_retry_sync=False`` — the async layer owns the retry pacing.

      Phase 2 (tool body): lock held per ``mode`` —
      ``mode="read"`` takes shared (multiple readers run concurrently);
      ``mode="write"`` holds the exclusive lock *continuously* from the
      refresh phase through the body, so no reader can slip in between
      refresh and write. The lock is never released between phases for
      writers — this is what preserves refresh→write atomicity even
      after the retry restructure.

    Mode defaults to ``read`` so any caller that omits the kwarg gets
    the safe-and-fast read path. Write tools must pass ``mode="write"``
    explicitly. Mixing ``force_pull=False`` with ``mode="write"`` is
    permitted but unusual — write tools normally pair both flags.

    Observability: when ``OVERLEAF_TIMING=1`` is set, emits a JSON log
    line on context exit with project, mode, elapsed_ms, and stale flag.
    Costs nothing when off (one env-var lookup per call). Format is
    documented in docs/API.md#observability as a stable interface.
    """
    timing_on = os.environ.get("OVERLEAF_TIMING") == "1"
    started = time.monotonic() if timing_on else 0.0
    stale = False
    warnings: list[str] = []

    try:
        # Checked before locking: a stale reader must queue only once, for the refresh.
        repo_path = get_repo_path(project.project_id)
        if (
            mode == "read"
            and not force_pull
            and _is_fresh(_pull_cache_key(project))
            and repo_path.exists()
        ):
            async with project_lock(project.project_id, shared=True):
                # Again: the edit it waited for may have found out that Overleaf changed.
                if _is_fresh(_pull_cache_key(project)):
                    yield ToolContext(repo=await _run_blocking(Repo, repo_path))
                    return

        # --- First refresh attempt under exclusive lock ---
        async with project_lock(project.project_id):
            repo, warnings, stale, transient_msg = await _refresh_once(
                project, force_pull=force_pull
            )
            if transient_msg is None and mode == "write":
                # Happy path / permanent stale fallback, write mode:
                # hold the exclusive lock straight through into the body
                # so no reader can slip in between refresh and write.
                # Type-narrowing assertion; _refresh_once's contract guarantees
                # non-None repo when transient_msg is None.
                assert repo is not None  # nosec B101
                yield ToolContext(repo=repo, warnings=warnings)
                return

        # --- Retry path: first attempt was transient. Sleep OUTSIDE the
        # lock so the 0.5–1.5 s backoff doesn't starve concurrent tools
        # that would otherwise be blocked on the writer lock. ---
        if transient_msg is not None:
            # Bandit B311 rationale: jitter for retry backoff, not a security primitive.
            delay = random.uniform(*_RETRY_DELAY_RANGE)  # nosec B311
            logger.info(
                "pull failed transiently for %s (retry in %.2fs): %s",
                project.project_id,
                delay,
                transient_msg,
            )
            await asyncio.sleep(delay)

            async with project_lock(project.project_id):
                repo, warnings, stale, transient2 = await _refresh_once(
                    project, force_pull=force_pull
                )
                if transient2 is not None:
                    # Second transient failure → promote to stale fallback.
                    logger.warning(
                        "pull failed twice for %s (giving up): %s",
                        project.project_id,
                        transient2,
                    )
                    repo = Repo(get_repo_path(project.project_id))
                    warnings = [f"⚠ could not refresh from Overleaf: {transient2}"]
                    stale = True
                if mode == "write":
                    assert repo is not None  # nosec B101  # see note above
                    yield ToolContext(repo=repo, warnings=warnings)
                    return

        # --- Read-mode body under shared lock ---
        # Type-narrowing; read-mode fallthrough always sets repo.
        assert repo is not None  # nosec B101
        async with project_lock(project.project_id, shared=True):
            yield ToolContext(repo=repo, warnings=warnings)
    except Exception as e:
        if not warnings:
            raise
        # The next call won't repeat them: they may say where unsaved work went.
        raise RuntimeError("\n\n".join([str(e), *warnings])) from e
    finally:
        if timing_on:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            _emit_timing_log(project, mode, elapsed_ms, stale)


def config_git_user(repo: Repo) -> None:
    """Configure git user.name and user.email, each if not already set on the repo.

    We catch the narrow set of errors GitPython raises when the key is
    missing from the config — ConfigParser's NoSectionError/NoOptionError.
    A bare ``except Exception`` previously swallowed programming errors
    here (e.g. repo API changes) and was the subject of commit f674243.
    """
    from configparser import NoOptionError, NoSectionError

    reader = repo.config_reader()
    for key, variable, default in (
        ("name", "OVERLEAF_GIT_AUTHOR_NAME", "Overleaf MCP"),
        ("email", "OVERLEAF_GIT_AUTHOR_EMAIL", "mcp@overleaf.local"),
    ):
        try:
            reader.get_value("user", key)
        except (NoOptionError, NoSectionError):  # expected on fresh clones
            with repo.config_writer() as config:
                config.set_value("user", key, os.environ.get(variable, default))
