"""MCP tool implementations.

Every tool is a plain async function. Schema generation is handled at
registration time — :mod:`~overleaf_mcp.server` wraps each of these with
``@mcp.tool()`` from FastMCP, which infers the JSON schema from the
:class:`typing.Annotated` signatures and ``Field(description=...)``
metadata below. The tool description comes from each function's docstring.

Why functions-plus-TOOLS-dict rather than decorators here?
  * Tests can call each tool as a normal async function without going
    through the MCP protocol (see ``tests/test_dispatcher.py``).
  * ``execute_tool(name, arguments)`` is preserved as a thin dispatcher
    shim so the test suite's existing call pattern keeps working.
  * ``server.py`` stays tiny (pure transport) and can switch frameworks
    by re-registering the same functions with a different decorator.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import random
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from git import GitCommandError, InvalidGitRepositoryError, Repo
from pydantic import Field
from typing_extensions import TypedDict  # pydantic needs this one before Python 3.12

from .config import ProjectConfig, load_config, resolve_project
from .git_ops import (
    _LAST_PULL,
    LocalChangesStashed,
    StaleRepoWarning,
    ToolContext,
    _open_repo,
    _pull_cache_key,
    _redact_url,
    _RETRY_DELAY_RANGE,
    _stash,
    _uncommitted,
    _still_cloning,
    _run_blocking,
    _TransientPullError,
    acquire_project,
    ensure_repo,
    get_repo_path,
    project_lock,
    refresh_repo,
    run_local,
    to_the_end,
    validate_path,
)
from .latex import DOCUMENT_START, parse_sections

logger = logging.getLogger(__name__)

OVERLEAF_API_URL = "https://www.overleaf.com/docs"


def _decode_msg(msg: str | bytes) -> str:
    """Normalize a GitPython commit message to ``str``.

    GitPython's ``Commit.message`` is typed ``str | bytes`` (it returns
    whichever encoding the commit object used). Formatting bytes in an
    f-string produces literal ``b'...'`` text in the response, which is
    a real bug that slipped through before mypy --strict caught it.

    Decoding uses ``errors="replace"`` — any non-UTF-8 byte is emitted
    as U+FFFD (``�``). This keeps the tool response readable on commit
    messages authored with legacy encodings; the tradeoff is that a
    malformed byte silently turns into a replacement character rather
    than raising. Callers inspecting the output should not treat it as
    a faithful round-trip of the original bytes.
    """
    return msg if isinstance(msg, str) else msg.decode("utf-8", errors="replace")


async def _push(repo: Repo, project: ProjectConfig, *, undo: bool = True) -> str | None:
    """Push local commits. Returns an error message, or None on success.

    The commit is named, not the branch: a push that timed out goes on in the
    background and must not pick up a later commit made with ``push=False``.

    A rejected commit is undone, so the edit can be retried on the current text,
    unless ``undo`` is false because the caller did not just make it.
    If Overleaf was unreachable it is kept, and the next pull replays it.
    """
    refspec = f"{repo.head.commit.hexsha}:refs/heads/{repo.active_branch.name}"
    try:
        await _run_blocking(repo.git.push, "--porcelain", "origin", refspec)
    except GitCommandError as e:
        # Git prints "!<tab>from:to<tab>[rejected] (reason)" for a refused commit.
        if rejected := re.search(r"!\t\S+\t(\[(?:remote )?rejected\].*)", str(e)):
            _LAST_PULL.pop(_pull_cache_key(project), None)  # next read must refresh
            reason = _redact_url(rejected[1])
            if not undo:
                return (
                    "Error: Overleaf rejected the push. The commits are kept locally and are "
                    "NOT on Overleaf yet. The project probably changed on Overleaf: call "
                    "push_pending again. If that fails too, sync_project shows why. "
                    f"{reason}"
                )
            try:
                await run_local(_undo_commit, repo)
            except GitCommandError as undo_error:
                return (
                    "Error: Overleaf rejected the push, and undoing the local commit failed. The "
                    "change is NOT on Overleaf, but the next successful edit will send it; do not "
                    f"repeat it. {reason} {_redact_url(str(undo_error).strip())}"
                )
            return (
                "Error: Overleaf rejected the push, so the change was NOT saved and the "
                "local commit was undone. The project probably changed on Overleaf: read "
                f"the file again, then retry. {reason}"
            )
        return (
            "Error: committed locally, but the push to Overleaf failed. The change is "
            "NOT on Overleaf yet; do not repeat the edit. push_pending or the next "
            f"successful edit will send it. {_redact_url(str(e).strip())}"
        )
    except asyncio.TimeoutError:
        return (
            "Error: committed locally, but the push to Overleaf did not finish in time. It "
            "may still arrive, so do not repeat the edit. push_pending will send it if not."
        )
    return None


def _undo_commit(repo: Repo) -> None:
    # reset --keep spares uncommitted work but trusts the index's file
    # stats, which GitPython leaves blank; status refreshes them.
    repo.git.status()
    repo.git.reset("--keep", "HEAD~1")


def _write(repo_path: Path, path: Path, data: bytes) -> None:
    """Replace a file in one step, so that a killed server can't leave half of it."""
    temporary = repo_path / ".git" / "overleaf-mcp.tmp"
    temporary.write_bytes(data)
    if path.exists():
        shutil.copymode(path, temporary)
    temporary.replace(path)


def _blob(repo: Repo, file: str) -> bytes | None:
    """Return a file's content in the last commit, or None if it isn't there."""
    try:
        item = repo.head.commit.tree / file
    except KeyError:
        return None
    if item.mode == 0o120000:  # a plain file on disk if Git can't make links, as on Windows
        raise ValueError(f"Path '{file}' is a symbolic link; use the real path")
    return bytes(item.data_stream.read()) if item.type == "blob" else None


def _committed(repo: Repo, repo_path: Path, file_path: str) -> tuple[Path, bytes | None]:
    """Resolve a file to change, and return its content in the last commit.

    The file on disk may hold what a killed edit left behind.
    """
    root = repo_path.resolve()
    path = validate_path(repo_path, file_path)
    if os.path.normcase(os.path.normpath(root / file_path)) != os.path.normcase(path):
        raise ValueError(f"Path '{file_path}' is or contains a symbolic link; use the real path")
    return path, _blob(repo, path.relative_to(root).as_posix())


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _splice(content: str, start: int, end: int, new: str) -> str:
    """Replace ``_lf(content)[start:end]``, keeping every other line ending as it is."""
    new = _lf(new)
    if "\r" not in content:
        return content[:start] + new + content[end:]
    units = re.findall(r"\r\n|.", content, re.DOTALL)  # one per character of _lf(content)
    ending = next(u for u in units if u in ("\r\n", "\r", "\n"))
    return "".join(units[:start]) + new.replace("\n", ending) + "".join(units[end:])


def _commit(repo: Repo, repo_path: Path, changes: Mapping[Path, str | None], msg: str) -> str:
    """Write files (``None`` deletes one) and commit them, or leave them as they were.

    A change left behind by a failed save would go to Overleaf with the next edit.
    So would one left by a killed server or made by hand: those are stashed first,
    and the returned note says so.
    """
    root = repo_path.resolve()
    files = {path: path.relative_to(root).as_posix() for path in changes}
    untracked = [f for path, f in files.items() if path.is_file() and _blob(repo, f) is None]
    note = _stash(repo, _uncommitted(repo) + untracked)
    originals: dict[Path, bytes | None] = {}
    index = repo.index
    head = repo.head.commit.hexsha
    try:
        for path in changes:
            originals[path] = path.read_bytes() if path.exists() else None
        for path, content in changes.items():
            if content is None:
                index.remove([f":(literal){files[path]}"])  # '*.tex' is a valid name
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _write(root, path, content.encode())
        if written := [files[path] for path, content in changes.items() if content is not None]:
            index.add(written)
        index.commit(msg)
    except Exception as e:
        for path, original in originals.items():
            with suppress(OSError):  # the disk may refuse again; do the rest anyway
                if original is None:
                    path.unlink(missing_ok=True)
                elif not path.exists() or path.read_bytes() != original:
                    _write(root, path, original)
        with suppress(GitCommandError):  # e.g. index.lock; report the first error
            repo.git.reset("--quiet", "--soft", head)  # a post-commit hook fails after the commit
            repo.git(literal_pathspecs=True).reset("--quiet", "--", *files.values())
        if note:
            try:
                repo.git.stash("pop")
            except GitCommandError:
                raise RuntimeError(f"{e}\n\n⚠ {note}") from e
        raise
    return note


async def _save(
    ctx: ToolContext,
    project: ProjectConfig,
    changes: Mapping[Path, str | None],
    msg: str,
    push: bool,
) -> str | None:
    """Commit and maybe push. Returns an error message, or None on success.

    A cancelled call waits for all of it, so that an edit Overleaf rejects is
    undone, not left for the next edit to push.
    """

    async def save() -> str | None:
        repo_path = get_repo_path(project.project_id)
        if note := await run_local(_commit, ctx.repo, repo_path, changes, msg):
            ctx.warnings.append(f"⚠ {note}")
        error = await _push(ctx.repo, project) if push else None
        if error:  # nobody sees the reply of a cancelled call
            logger.warning("%s: %s", project.project_id, error)
        return error

    return await to_the_end(save())


async def _read_text(path: Path, limit: int = -1, errors: str = "strict") -> str:
    """Read up to *limit* characters without holding up other calls."""

    def read() -> str:
        with path.open(encoding="utf-8", errors=errors) as file:
            return file.read(limit)

    return await run_local(read)  # Windows can't replace a file that is still open


def _project_files(repo_path: Path) -> list[Path]:
    """Return visible files relative to the repo, without descending into ``.git``."""
    files: list[Path] = []
    for root, dirs, names in os.walk(repo_path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        paths = (Path(root, n) for n in names if not n.startswith("."))
        files.extend(p.relative_to(repo_path) for p in paths if p.is_file())
    return files


# --- Common parameter annotations (reused across tools) -------------------

_ProjectName = Annotated[
    str | None,
    Field(description="Project key from config (default project if omitted)"),
]
_GitToken = Annotated[str | None, Field(description="Use with project_id instead of config")]
_ProjectId = Annotated[str | None, Field(description="Use with git_token instead of config")]
_CommitMessage = Annotated[str | None, Field(description="Git commit message")]
_DryRun = Annotated[bool, Field(description="Preview only: still pulls, but writes nothing")]
_Push = Annotated[bool, Field(description="If false, only commit; push_pending sends it later")]


# === CREATE OPERATIONS ===


async def create_project(
    content: Annotated[
        str,
        Field(description="LaTeX content for the project (raw .tex content or base64-encoded zip)"),
    ],
    project_name: Annotated[str | None, Field(description="Optional name for the project")] = None,
    engine: Annotated[
        str,
        Field(description="TeX engine to use (default: pdflatex)"),
    ] = "pdflatex",
    is_zip: Annotated[
        bool, Field(description="If true, content is base64-encoded zip file")
    ] = False,
) -> str:
    """Create a new Overleaf project from LaTeX content.

    Returns an ``overleaf.com/docs?snip_uri=...`` URL that the user opens
    in their browser to create the project. The human click is by design,
    not a limitation we can work around.
    """
    # Rationale (verified 2026-04-16): Overleaf's only publicly documented
    # "developer API" is this snip_uri form endpoint (see overleaf.com/devs).
    # There is NO documented REST endpoint for server-to-server project
    # creation — git tokens authenticate git transport only, and the
    # available REST surface is limited to operations on already-existing
    # projects. Third-party libraries (pyoverleaf etc.) rely on session
    # cookies or reverse-engineered internal endpoints, which are ToS-risky
    # and fragile. The snip_uri pattern is the supported path.
    if is_zip:
        mime_type = "application/zip"
        data = content  # Already base64 encoded
    else:
        mime_type = "application/x-tex"
        data = base64.b64encode(content.encode()).decode()

    snip_uri = f"data:{mime_type};base64,{data}"

    form_data: dict[str, str] = {"snip_uri": snip_uri, "engine": engine}
    if project_name:
        form_data["snip_name"] = project_name

    params = "&".join(f"{k}={quote(str(v))}" for k, v in form_data.items())

    return (
        f"To create the project, open this URL in your browser:\n\n"
        f"{OVERLEAF_API_URL}?{params}\n\n"
        f"Or use the following form data to POST to {OVERLEAF_API_URL}:\n"
        f"- snip_uri: {snip_uri[:100]}...\n"
        f"- engine: {engine}"
    )


async def create_file(
    file_path: Annotated[
        str, Field(description="Path for the new file (e.g., 'chapters/intro.tex')")
    ],
    content: Annotated[str, Field(description="Content for the new file")],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Create a new file in an existing Overleaf project.

    Commits and pushes the changes immediately (unless ``push=False``).
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    msg = commit_message or f"Add {file_path}"

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)

        if committed is not None or target_path.is_dir():
            return ctx.wrap(
                f"Error: File '{file_path}' already exists. Use edit_file to modify it."
            )

        if dry_run:
            return ctx.wrap(
                f"Dry run: would create '{file_path}'\n"
                f"Content size: {len(content)} chars\n"
                f"No changes were written."
            )

        if error := await _save(ctx, project, {target_path: content}, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Created{' and pushed' if push else ''} '{file_path}'")


# === READ OPERATIONS ===


async def list_projects() -> str:
    """List all configured Overleaf projects."""
    config = load_config()

    if not config.projects:
        return (
            "No projects configured.\n\n"
            "Create 'overleaf_config.json' with:\n"
            "{\n"
            '  "projects": {\n'
            '    "my-project": {\n'
            '      "name": "My Project",\n'
            '      "projectId": "YOUR_PROJECT_ID",\n'
            '      "gitToken": "YOUR_GIT_TOKEN"\n'
            "    }\n"
            "  }\n"
            "}\n\n"
            "Or set OVERLEAF_PROJECT_ID and OVERLEAF_GIT_TOKEN environment variables."
        )

    lines = ["Configured projects:"]
    for key, proj in config.projects.items():
        default_marker = " (default)" if key == config.default_project else ""
        lines.append(f"  - {key}: {proj.name}{default_marker}")

    return "\n".join(lines)


async def list_files(
    extension: Annotated[
        str,
        Field(
            description=(
                "Exact extension match including the leading dot, "
                "case-sensitive (e.g., '.tex', '.bib', '.cls'). "
                "Empty = all files."
            )
        ),
    ] = "",
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """List files in an Overleaf project (paths only, sorted).

    For project orientation including commit and section structure,
    prefer status_summary.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    async with acquire_project(project, force_pull=False) as ctx:
        files = sorted(
            f.as_posix()
            for f in _project_files(repo_path)
            if not extension or f.suffix == extension
        )

        if not files:
            return ctx.wrap(f"No files found{' with extension ' + extension if extension else ''}")

        return ctx.wrap(
            f"Files in project '{project.name}':\n" + "\n".join(f"  - {f}" for f in files)
        )


async def read_file(
    file_path: Annotated[
        str,
        Field(
            description=(
                "Path to a text file within the project, e.g. 'main.tex', "
                "'chapters/intro.tex', 'refs.bib'. Binary files (PDF, "
                "images) can't be read."
            )
        ),
    ],
    max_bytes: Annotated[
        int,
        Field(
            description=(
                "Truncate output to this many characters (default: 200000, "
                "ceiling: 2000000). Guards against multi-MB files flooding "
                "the context window. Truncation is marked with "
                "[file truncated at N characters]."
            )
        ),
    ] = 200000,
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Read the full text content of a file from an Overleaf project.

    For LaTeX section-level access prefer get_section_content (lighter
    response).
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    # Clamp to a sane band — same defensive pattern as get_diff.
    max_bytes = max(1000, min(2_000_000, max_bytes))

    async with acquire_project(project, force_pull=False) as ctx:
        target_path = validate_path(repo_path, file_path)

        if not target_path.is_file():
            return ctx.wrap(f"Error: File '{file_path}' not found")

        content = await _read_text(target_path, max_bytes + 1)
        truncated = len(content) > max_bytes
        if truncated:
            content = content[:max_bytes]

        body = f"Content of '{file_path}':\n\n{content}"
        if truncated:
            body += f"\n\n[file truncated at {max_bytes} characters]"
        return ctx.wrap(body)


async def get_sections(
    file_path: Annotated[str, Field(description="Path to the LaTeX file")],
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Parse a LaTeX file and extract its section structure.

    Returns section types, titles, and content previews.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    async with acquire_project(project, force_pull=False) as ctx:
        target_path = validate_path(repo_path, file_path)

        if not target_path.is_file():
            return ctx.wrap(f"Error: File '{file_path}' not found")

        content = await _read_text(target_path)
        sections = parse_sections(content)

        if not sections:
            return ctx.wrap(f"No sections found in '{file_path}'")

        lines = [f"Sections in '{file_path}':"]
        for s in sections:
            lines.append(f"\n[{s['type']}] {s['title']}")
            lines.append(f"  Preview: {s['preview'][:100]}...")

        return ctx.wrap("\n".join(lines))


async def get_section_content(
    file_path: Annotated[str, Field(description="Path to the LaTeX file")],
    section_title: Annotated[str, Field(description="Title of the section to retrieve")],
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Get the full content of a specific section by its title."""
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    async with acquire_project(project, force_pull=False) as ctx:
        target_path = validate_path(repo_path, file_path)

        if not target_path.is_file():
            return ctx.wrap(f"Error: File '{file_path}' not found")

        content = await _read_text(target_path)
        sections = parse_sections(content)
        matches = [s for s in sections if s["title"].lower() == section_title.lower()]

        if not matches:
            available = ", ".join(f"'{s['title']}'" for s in sections)
            return ctx.wrap(
                f"Error: Section '{section_title}' not found. Available sections: {available}"
            )

        if len(matches) > 1:
            ctx.warnings.append(f"⚠ {len(matches)} sections have this title; this is the first")

        section_content = content[matches[0]["start_pos"] : matches[0]["end_pos"]]
        return ctx.wrap(f"Content of section '{section_title}':\n\n{section_content}")


async def list_history(
    limit: Annotated[
        int,
        Field(description="Maximum number of commits to show (default: 20, max: 200)"),
    ] = 20,
    file_path: Annotated[str | None, Field(description="Filter history to a specific file")] = None,
    since: Annotated[
        str | None,
        Field(description="Show commits after this date (e.g., '2025-01-01', '2.weeks')"),
    ] = None,
    until: Annotated[
        str | None,
        Field(description="Show commits before this date (e.g., '2025-06-01', '1.month')"),
    ] = None,
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Show git commit history for the project."""
    project = resolve_project(project_name, git_token, project_id)
    limit = max(1, min(limit, 200))  # Git reads a negative count as no limit

    kwargs: dict[str, Any] = {"max_count": limit}
    if file_path:
        kwargs["paths"] = file_path
    if since:
        kwargs["after"] = since
    if until:
        kwargs["before"] = until

    async with acquire_project(project, force_pull=False) as ctx:
        # iter_commits walks the object db via subprocess — off the loop.
        commits = await _run_blocking(lambda: list(ctx.repo.iter_commits(**kwargs)))

        if not commits:
            return ctx.wrap("No commits found")

        # Shallow clones (OVERLEAF_SHALLOW_CLONE=1) silently cap history at
        # the shallow depth. Without this warning, a caller getting fewer
        # commits than requested has no way to tell whether the project
        # genuinely only has N commits or whether shallow depth is
        # truncating them. Attach a warning whenever the repo is shallow
        # and the result is shorter than the requested limit.
        try:
            is_shallow = (Path(ctx.repo.git_dir) / "shallow").exists()
        except (TypeError, OSError):  # pragma: no cover — mocked-repo paths
            is_shallow = False
        if is_shallow and len(commits) < limit:
            ctx.warnings.append(
                "⚠ history may be truncated by shallow clone "
                "(OVERLEAF_SHALLOW_CLONE=1); disable it or raise "
                "OVERLEAF_SHALLOW_DEPTH to see deeper history"
            )

        lines = [f"Commit history (showing {len(commits)}/{limit}):"]
        for c in commits:
            date = c.committed_datetime.strftime("%Y-%m-%d %H:%M")
            lines.append(f"\n{c.hexsha[:8]} | {date} | {c.author.name}")
            lines.append(f"  {_decode_msg(c.message).strip()[:100]}")

        return ctx.wrap("\n".join(lines))


async def get_diff(
    from_ref: Annotated[
        str,
        Field(description="Starting reference (commit hash, branch, or 'HEAD~n')"),
    ] = "HEAD",
    to_ref: Annotated[
        str | None, Field(description="Ending reference (default: working tree)")
    ] = None,
    file_path: Annotated[str | None, Field(description="Filter diff to a specific file")] = None,
    paths: Annotated[list[str] | None, Field(description="Filter diff to multiple files")] = None,
    mode: Annotated[
        str,
        Field(
            description=(
                "Output mode: 'unified' = full patch text (default), "
                "'stat' = file-level change counts (very compact), "
                "'name-only' = just the list of changed paths (ultra compact). "
                "Prefer 'stat' or 'name-only' for large diffs when an agent "
                "just needs to know WHICH files changed, not the contents."
            )
        ),
    ] = "unified",
    context_lines: Annotated[
        int,
        Field(
            description="Number of context lines in unified diff (0-10, default: 3). Ignored for stat/name-only."
        ),
    ] = 3,
    max_output_chars: Annotated[
        int,
        Field(description="Truncate diff output to this many characters (default: 120000)"),
    ] = 120000,
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Get git diff for the project or specific files.

    Supports three output modes:
    - ``unified`` (default): full unified patch with configurable context.
    - ``stat``: per-file change counts (``git diff --stat``).
    - ``name-only``: just the list of changed paths.
    """
    if mode not in {"unified", "stat", "name-only"}:
        return f"Error: unknown diff mode '{mode}'. Valid modes: 'unified', 'stat', 'name-only'."
    # A ref starting with "-" is parsed as an option; --output= writes any file.
    if from_ref.startswith("-") or (to_ref and to_ref.startswith("-")):
        return "Error: from_ref and to_ref must be Git references, not options."

    project = resolve_project(project_name, git_token, project_id)
    context_lines = max(0, min(10, context_lines))
    max_output_chars = max(2000, min(500000, max_output_chars))

    path_filters: list[str] = []
    if file_path:
        path_filters.append(file_path)
    if paths:
        path_filters.extend(paths)

    # Mode-specific git args. Unified takes -U<n>; stat/name-only replace
    # the format entirely and ignore context_lines.
    if mode == "unified":
        diff_args: list[str] = [f"-U{context_lines}"]
    elif mode == "stat":
        diff_args = ["--stat"]
    else:  # name-only
        diff_args = ["--name-only"]

    if to_ref:
        diff_args.extend([from_ref, to_ref])
    else:
        diff_args.append(from_ref)

    # The user's own Git settings may add colors or replace the diff program.
    diff_args = ["--no-ext-diff", "--no-color", *diff_args, "--", *path_filters]

    async with acquire_project(project, force_pull=False) as ctx:
        try:
            diff = await _run_blocking(ctx.repo.git.diff, *diff_args)
        except GitCommandError as e:
            # Redact defensively — git's stderr rarely echoes the remote URL
            # on a diff, but any path that surfaces GitCommandError.stderr
            # to a tool response must go through _redact_url.
            return ctx.wrap(f"Error getting diff: {_redact_url(str(e))}")

        if not diff:
            return ctx.wrap("No differences found")

        truncated = len(diff) > max_output_chars
        if truncated:
            diff = diff[:max_output_chars]

        # Label the output by mode so callers can tell what they got
        # without parsing the git output itself.
        header = {
            "unified": "Diff:",
            "stat": "Diff (stat):",
            "name-only": "Changed files:",
        }[mode]

        result = f"{header}\n\n{diff}"
        if truncated:
            result += "\n\n[diff truncated]"
        return ctx.wrap(result)


async def status_summary(
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Project overview: file inventory, latest commit, main-document section tree.

    Use this for first-look orientation on an unfamiliar project — one
    call replaces list_files + list_history + get_sections.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    async with acquire_project(project, force_pull=False) as ctx:
        # File inventory
        all_files = _project_files(repo_path)
        tex_files = [f for f in all_files if f.suffix == ".tex"]

        # Latest commit
        try:
            head = ctx.repo.head.commit
            last_commit = (
                f"{head.hexsha[:8]} | "
                f"{head.committed_datetime.strftime('%Y-%m-%d %H:%M')} | "
                f"{head.author.name} | {_decode_msg(head.message).strip()[:80]}"
            )
        except ValueError:
            last_commit = "(no commits)"

        # Branch
        try:
            branch = ctx.repo.active_branch.name
        except TypeError:
            branch = "(detached HEAD)"

        # Section structure of main .tex file
        structure_lines = []
        main_tex = None
        for tf in tex_files:
            full = repo_path / tf
            text = await _read_text(full, errors="replace")
            if r"\documentclass" in text or DOCUMENT_START.search(text):
                main_tex = tf
                sections = parse_sections(text)
                for s in sections:
                    structure_lines.append(f"  [{s['type']}] {s['title']}")
                break

        lines = [
            f"Project: {project.name}",
            f"Branch: {branch}",
            f"Files: {len(all_files)} total, {len(tex_files)} .tex",
            f"Last commit: {last_commit}",
        ]
        if main_tex:
            lines.append(f"\nMain document: {main_tex.as_posix()}")
            if structure_lines:
                lines.append("Sections:")
                lines.extend(structure_lines)
            else:
                lines.append("(no sections found)")
        else:
            lines.append("\n(no main .tex file detected)")

        return ctx.wrap("\n".join(lines))


# === UPDATE OPERATIONS ===


def _replace(content: str, old: str, new: str, file_path: str) -> tuple[str, str | None]:
    """Replace *old*, which must occur exactly once. Returns (new content, error)."""
    text, old = _lf(content), _lf(old)
    if not old:
        return content, "Error: old_string is empty. Use rewrite_file to replace a whole file."
    start = text.find(old)
    if start == -1:
        preview = text[:500] + "..." if len(text) > 500 else text
        return content, f"Error: old_string not found in '{file_path}'. File preview:\n{preview}"
    if text.find(old, start + 1) != -1:  # matches may overlap: 'aa' occurs twice in 'aaa'
        return content, (
            f"Error: old_string appears more than once in '{file_path}'. "
            f"Make it more specific to match exactly once."
        )
    return _splice(content, start, start + len(old), new), None


async def edit_file(
    file_path: Annotated[str, Field(description="Path to the file to edit")],
    old_string: Annotated[str, Field(description="The exact text to find and replace")],
    new_string: Annotated[str, Field(description="The text to replace it with")],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Make surgical edits to a file by replacing specific text.

    The ``old_string`` must match exactly (including whitespace) and must
    occur exactly once in the file. Commits and pushes immediately.
    For several edits, edit_files is much faster.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    msg = commit_message or f"Edit {file_path}"

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)

        if committed is None:
            return ctx.wrap(f"Error: File '{file_path}' not found")

        new_content, error = _replace(committed.decode(), old_string, new_string, file_path)
        if error:
            return ctx.wrap(error)

        if dry_run:
            return ctx.wrap(
                f"Dry run: would edit '{file_path}'\n"
                f"Replacing {len(old_string)} chars with {len(new_string)} chars\n"
                f"No changes were written."
            )

        if error := await _save(ctx, project, {target_path: new_content}, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Edited{' and pushed' if push else ''} '{file_path}'")


class _Edit(TypedDict):
    file_path: Annotated[str, Field(description="Path to the file to edit")]
    old_string: Annotated[str, Field(description="Exact text to replace; must occur exactly once")]
    new_string: Annotated[str, Field(description="The text to replace it with")]


async def edit_files(
    edits: Annotated[
        list[_Edit],
        Field(min_length=1, description="Applied in order; later edits see earlier ones"),
    ],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Make several text replacements, in one or more files, as a single commit and push.

    All or nothing: if any edit fails to match, no file is changed.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        # Keyed by resolved path, so 'a.tex' and './a.tex' are the same file.
        contents: dict[Path, str] = {}
        for number, edit in enumerate(edits, 1):
            file_path = edit["file_path"]
            target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)
            error: str | None
            if committed is None:
                error = f"Error: File '{file_path}' not found"
            else:
                if target_path not in contents:
                    contents[target_path] = committed.decode()
                contents[target_path], error = _replace(
                    contents[target_path], edit["old_string"], edit["new_string"], file_path
                )
            if error:
                return ctx.wrap(
                    f"{error}\n\nThis was edit {number} of {len(edits)}. No changes were written."
                )

        root = repo_path.resolve()
        files = [path.relative_to(root).as_posix() for path in contents]
        summary = f"{len(edits)} edit(s) to " + ", ".join(f"'{f}'" for f in files)
        if dry_run:
            return ctx.wrap(f"Dry run: would apply {summary}\nNo changes were written.")

        msg = commit_message or f"Edit {', '.join(files)}"
        if error := await _save(ctx, project, contents, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Applied{' and pushed' if push else ''} {summary}")


async def rewrite_file(
    file_path: Annotated[str, Field(description="Path to the file to rewrite")],
    content: Annotated[str, Field(description="New content for the entire file")],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Replace entire file contents. Commits and pushes immediately.

    For surgical changes prefer edit_file (smaller diffs, easier review,
    safer when the file has uncommitted divergent edits upstream).
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    msg = commit_message or f"Rewrite {file_path}"

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)

        if committed is None:
            return ctx.wrap(f"Error: File '{file_path}' not found. Use create_file to create it.")

        if dry_run:
            return ctx.wrap(
                f"Dry run: would rewrite '{file_path}'\n"
                f"Existing size: {len(committed)} bytes\n"
                f"New size: {len(content)} chars\n"
                f"No changes were written."
            )

        if error := await _save(ctx, project, {target_path: content}, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Rewrote{' and pushed' if push else ''} '{file_path}'")


async def update_section(
    file_path: Annotated[str, Field(description="Path to the LaTeX file")],
    section_title: Annotated[str, Field(description="Title of the section to update")],
    new_content: Annotated[
        str,
        Field(description="New content for the section (excluding the section header)"),
    ],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Update a specific section in a LaTeX file by its title.

    Commits and pushes immediately.
    """
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    msg = commit_message or f"Update section '{section_title}'"

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)

        if committed is None:
            return ctx.wrap(f"Error: File '{file_path}' not found")

        content = committed.decode()
        sections = parse_sections(_lf(content))

        matches = [s for s in sections if s["title"].lower() == section_title.lower()]

        if not matches:
            available = ", ".join(f"'{s['title']}'" for s in sections)
            return ctx.wrap(
                f"Error: Section '{section_title}' not found. Available sections: {available}"
            )

        if len(matches) > 1:
            return ctx.wrap(
                f"Error: {len(matches)} sections in '{file_path}' are titled '{section_title}'. "
                "Use edit_file to change one of them."
            )
        section = matches[0]

        if dry_run:
            old_len = section["end_pos"] - section["body_pos"]
            return ctx.wrap(
                f"Dry run: would update section '{section_title}' in '{file_path}'\n"
                f"Old section body: {old_len} chars\n"
                f"New section body: {len(new_content)} chars\n"
                f"No changes were written."
            )

        body = f"\n{new_content.strip()}\n"
        new_file_content = _splice(content, section["body_pos"], section["end_pos"], body)

        if error := await _save(ctx, project, {target_path: new_file_content}, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Updated section '{section_title}'{' and pushed' if push else ''}")


async def sync_project(
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Sync the local project with Overleaf (pull latest changes).

    This is the explicit "refresh now" escape hatch — it always force-pulls
    and reports refresh errors hard rather than falling back to stale
    state like the read tools do.
    """
    # Unlike the other tools, sync_project cannot use acquire_project()
    # directly: that helper swallows StaleRepoWarning and returns a
    # degraded ToolContext, whereas this tool's contract is to report
    # the refresh error to the caller. Instead we hold the per-project
    # lock manually (same serialization guarantee) and let errors
    # propagate out of ensure_repo.
    #
    # Retry orchestration mirrors ``acquire_project``: ``_retry_sync=False``
    # so the transient-retry backoff runs as an ``asyncio.sleep`` with
    # the writer lock released, not as a ``time.sleep`` in the worker
    # thread. Concurrent tools against the same project are free to run
    # during the 0.5–1.5 s backoff window.
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)

    # Pre-flight: cold-clone shortcut + dirty-check, under exclusive.
    async with project_lock(project.project_id):
        if not repo_path.exists():
            # Cold clone has no transient/retry semantics — clone_from either
            # succeeds or raises GitCommandError. Keep it inside the lock.
            try:
                await _run_blocking(ensure_repo, project, force_pull=True)
                return f"Cloned project '{project.name}'"
            except asyncio.TimeoutError:
                return f"Error syncing: {_still_cloning(project.project_id)}"
            except StaleRepoWarning as w:
                return f"Error syncing: {_redact_url(str(w))}"
            except GitCommandError as e:
                return f"Error syncing: {_redact_url(str(e))}"

        # is_dirty() is safe here because we hold the lock — no other tool
        # can be mid-commit against this working tree.
        try:
            dirty = await run_local(lambda: _open_repo(repo_path).is_dirty())
        except StaleRepoWarning as w:
            return f"Error syncing: {w}"
        except InvalidGitRepositoryError:
            dirty = False  # refresh_repo replaces the clone
        if dirty:
            return "Error syncing: Local changes exist. Commit or discard them before syncing."

    # Refresh path: up to two attempts. Each attempt runs under the writer
    # lock; between attempts the lock is released so the backoff sleep
    # doesn't block concurrent tools.
    note = ""

    async def _attempt() -> tuple[bool, str | None]:
        """Single refresh attempt under exclusive. Returns
        ``(success, transient_msg)``. ``success=True`` → refresh
        completed. ``transient_msg`` non-None → transient failure, retry
        advised. StaleRepoWarning / GitCommandError propagate out."""
        nonlocal note
        async with project_lock(project.project_id):
            try:
                await refresh_repo(project, force_pull=True)
                return True, None
            except LocalChangesStashed as w:
                note = f"\n\n⚠ {w}"
                return True, None
            except _TransientPullError as te:
                return False, _redact_url(str(te).strip())

    try:
        ok, transient_msg = await _attempt()
    except StaleRepoWarning as w:
        return f"Error syncing: {_redact_url(str(w))}"
    except GitCommandError as e:
        return f"Error syncing: {_redact_url(str(e))}"
    if ok:
        return f"Synced project '{project.name}' with Overleaf{note}"

    # Transient failure on first attempt — backoff outside the lock.
    # Bandit B311 rationale: jitter for retry backoff, not a security primitive.
    delay = random.uniform(*_RETRY_DELAY_RANGE)  # nosec B311
    logger.info(
        "pull failed transiently for %s (retry in %.2fs): %s",
        project.project_id,
        delay,
        transient_msg,
    )
    await asyncio.sleep(delay)

    try:
        ok, transient_msg2 = await _attempt()
    except StaleRepoWarning as w:
        return f"Error syncing: {_redact_url(str(w))}"
    except GitCommandError as e:
        return f"Error syncing: {_redact_url(str(e))}"
    if ok:
        return f"Synced project '{project.name}' with Overleaf{note}"
    # Both attempts transient — report the last failure. sync_project's
    # contract is hard-fail on refresh errors (no stale fallback).
    return f"Error syncing: {transient_msg2}"


async def push_pending(
    project_name: _ProjectName = None,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Push commits that are only local, from push=false or a push that failed.

    Pulls first and places them on top of any newer changes from Overleaf.
    """
    project = resolve_project(project_name, git_token, project_id)

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        commits = await _run_blocking(lambda: list(ctx.repo.iter_commits("@{upstream}..HEAD")))
        if not commits:
            return ctx.wrap("Nothing to push: there are no unpushed local commits")
        if error := await _push(ctx.repo, project, undo=False):
            return ctx.wrap(error)

        lines = [f"Pushed {len(commits)} commit(s):"]
        lines += [f"  {c.hexsha[:8]} {_decode_msg(c.message).strip()[:100]}" for c in commits]
        return ctx.wrap("\n".join(lines))


# === DELETE OPERATIONS ===


async def delete_file(
    file_path: Annotated[str, Field(description="Path to the file to delete")],
    commit_message: _CommitMessage = None,
    project_name: _ProjectName = None,
    dry_run: _DryRun = False,
    push: _Push = True,
    git_token: _GitToken = None,
    project_id: _ProjectId = None,
) -> str:
    """Delete a file from an Overleaf project. Commits and pushes immediately."""
    project = resolve_project(project_name, git_token, project_id)
    repo_path = get_repo_path(project.project_id)
    msg = commit_message or f"Delete {file_path}"

    async with acquire_project(project, force_pull=True, mode="write") as ctx:
        target_path, committed = await run_local(_committed, ctx.repo, repo_path, file_path)

        if committed is None:
            return ctx.wrap(f"Error: File '{file_path}' not found")

        if dry_run:
            return ctx.wrap(
                f"Dry run: would delete '{file_path}' ({len(committed)} bytes)\nNo changes were written."
            )

        if error := await _save(ctx, project, {target_path: None}, msg, push):
            return ctx.wrap(error)

        return ctx.wrap(f"Deleted{' and pushed' if push else ''} '{file_path}'")


# ---------------------------------------------------------------------------
# Registration table + dispatcher shim
# ---------------------------------------------------------------------------

# Name -> implementation. server.py iterates this to register each tool with
# the MCP framework; tests use execute_tool() to invoke tools by name.
# Typed as Callable[..., Awaitable[str]] — each tool is an async function
# returning the response text. Precise signatures vary per tool; FastMCP
# and the dispatcher shim both accept kwargs so ``...`` is accurate.
TOOLS: dict[str, Callable[..., Awaitable[str]]] = {
    "create_project": create_project,
    "create_file": create_file,
    "list_projects": list_projects,
    "list_files": list_files,
    "read_file": read_file,
    "get_sections": get_sections,
    "get_section_content": get_section_content,
    "list_history": list_history,
    "get_diff": get_diff,
    "status_summary": status_summary,
    "edit_file": edit_file,
    "edit_files": edit_files,
    "rewrite_file": rewrite_file,
    "update_section": update_section,
    "sync_project": sync_project,
    "push_pending": push_pending,
    "delete_file": delete_file,
}


async def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    """Dispatch a tool call by name. Kept for test compatibility.

    The MCP framework in :mod:`~overleaf_mcp.server` calls the registered
    functions directly; tests that want a dict-based dispatch call this
    shim instead.
    """
    fn = TOOLS.get(name)
    if fn is None:
        return f"Unknown tool: {name}"
    return await fn(**arguments)


async def list_tools() -> list[Any]:
    """Return MCP-compatible ``Tool`` objects for every registered tool.

    This is a compatibility shim kept for tests that introspect the tool
    schemas (see ``tests/test_server.py``). Clients speaking MCP go through
    :mod:`~overleaf_mcp.server`'s FastMCP instance, not through here.

    The schemas are derived from each function's ``Annotated``/``Field``
    signature via ``pydantic.TypeAdapter`` — identical to what FastMCP
    emits over the wire, so test assertions on the schema shape stay
    truthful about what MCP clients actually see.
    """
    from inspect import Parameter, signature

    from mcp.types import Tool as MCPTool
    from pydantic import TypeAdapter

    out: list[Any] = []
    for name, fn in TOOLS.items():
        sig = signature(fn)
        properties: dict[str, Any] = {}
        required: list[str] = []
        for pname, param in sig.parameters.items():
            # Resolve the annotation through TypeAdapter to get a JSON
            # schema fragment — this handles Annotated[..., Field(...)]
            # and strips NoneType alternates the same way FastMCP does.
            annotation = param.annotation if param.annotation is not Parameter.empty else str
            try:
                schema = TypeAdapter(annotation).json_schema()
            except Exception:
                schema = {"type": "string"}
            # Strip pydantic-specific keys that aren't part of MCP schemas.
            schema.pop("title", None)
            if param.default is Parameter.empty:
                required.append(pname)
            else:
                schema["default"] = param.default
            properties[pname] = schema

        input_schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            input_schema["required"] = required

        out.append(
            # Wire names via model_validate: the Python field name differs in mcp 1.x and 2.x.
            MCPTool.model_validate(
                {
                    "name": name,
                    "description": (fn.__doc__ or "").strip().split("\n\n")[0],
                    "inputSchema": input_schema,
                }
            )
        )
    return out
