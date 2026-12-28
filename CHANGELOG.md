# Changelog

All notable changes to this project. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning
follows [SemVer](https://semver.org/).

## [1.1.4] — 2026-12-27

### Fixed

- **An edit could publish what a killed server left behind**, such as half of
  another edit or a file cut off in the middle. Every edit now starts from the
  last commit. When it saves, uncommitted changes in the local clone go to
  `git stash`, and the reply says so. Files are replaced in one step, never
  written halfway.
- **`delete_file` could delete other files.** A file named like a pattern, such
  as `*.tex`, took every match with it, and a symbolic link took its target.
  Edits through symbolic links are now refused.
- **`update_section` could delete the next section** if its heading was split by
  a comment, as in `\section%` with `{Title}` on the next line, and everything
  after `\end {document}` if that was written with a space or comment. If several
  sections have the given title, it now refuses instead of changing the first.
- `update_section` took headings inside command definitions in the preamble for
  sections, and missed headings after a `%` in inline code such as `\lstinline` or `\verb[`.
- Edits changed every line ending in files with Windows line endings.
- `edit_file` and `edit_files` missed that `aa` occurs twice in `aaa`, and
  changed the first. An empty `old_string` is refused.
- A push that timed out or was cancelled could also send a later edit made with
  `push=false`.
- Cloning a project could delete the unfinished download of another one whose ID
  starts the same way.
- Cancelling a call at the wrong moment could keep an edit that Overleaf had
  rejected, or leave the clone being repaired after its lock was released. On
  Python 3.10 it could also leave a waiting read stuck.
- On Windows, a read could see another server's edit half done.
- A failed call now also says if uncommitted or unpushed changes were moved out
  of the way. Before, only successful replies did, and the next call had nothing
  left to report. The same goes for a damaged clone that was replaced, and for
  clean-up steps that fail.
- Waiting for a cancelled call kept one CPU core busy.
- **An edit that was not pushed yet could disappear** if someone made the same
  change on Overleaf and then reverted it.
- A read could show old text without a warning if the cache expired at the wrong
  moment, or if the read had waited for an edit that Overleaf then rejected.
- With Git's `rebase.autoStash` or `merge.autoStash` turned on, a refresh could
  leave conflict markers in a file.
- A refresh could overwrite an ignored local file that someone had also added on
  Overleaf. It now goes to `git stash` first.
- Replaying unpushed commits could fail if Git knew your name but not your email.
- `status_summary` did not find a main document that starts with `\begin {document}`.
- Tools held up every other call while they checked or loaded large files.
- With `OVERLEAF_STRUCTURED=1`, replies of `sync_project`, `list_projects` and
  `create_project`, and some errors, had no envelope.
- `get_diff` followed the user's own Git settings for colors and external diff
  programs, and took a file name for a revision.
- Clearer errors for timeouts, for folders given as files, and for projects
  without `projectId` or `gitToken` in the config file.
- **The Claude Desktop bundle only started with the Python version it was built
  with**, on the same kind of computer. It now holds just the source, and Claude
  Desktop installs Python and the dependencies on first use. The file shrinks
  from 17 MB to 0.3 MB.
- **Failed calls looked like successes.** Errors such as "File not found" now
  carry MCP's error flag. The text is the same, except that "Section not found"
  now starts with `Error:` and a sync refused because of local changes with
  `Error syncing:`.
- Fields left blank in Claude Desktop broke the server: an unset project ID and
  token were taken for real ones, and an empty config file path made every tool
  fail.
- `list_history` with a negative limit returned the whole history.

### Changed

- The server tells clients what it is for and how its tools fit together, and
  reports its own version instead of FastMCP's.
- Startup no longer waits for FastMCP's update check, which took up to 2 s when
  PyPI could not be reached.

---

## [1.1.3] — 2026-12-25

### Fixed

- **Several Claude sessions could corrupt each other's edits.** Each session
  starts its own server on the same clone, and nothing kept them apart. In a
  local test with four servers, 8 of 24 new files never reached the test
  remote. They now take turns.
- **An edit that failed could reach Overleaf later.** If saving failed, the
  change stayed staged and went out with the next edit. All write tools now
  restore the files.
- **A killed server could block a project for good.** Half-finished clones,
  leftover Git lock files (after 60 s) and uncommitted changes that block an
  update are now cleared up. No work is deleted: a broken clone is renamed,
  uncommitted changes go to `git stash`.
- **A pull that timed out could change files later**, while another tool was
  using them. Only the download can now time out.
- A first download that takes longer than `OVERLEAF_GIT_TIMEOUT` goes on in the
  background, and the error says so. Retries don't start another one.
- A push that timed out raised an empty error. It now says that the change is
  committed, may still arrive, and must not be repeated.
- Cancelling a call no longer releases the project while files are being saved.
- A project's display name works wherever its key does, including in
  `defaultProject`.

### Changed

- Checking for changes skips the merge step when there are none: 67 ms → 52 ms
  of local time, on top of the network.

---

## [1.1.2] — 2026-12-25

### Added

- **`edit_files`** — several replacements across files in one commit and push.
  Ten edits take one pull and one push instead of ten of each. All or nothing.
- **`push_pending`** — pushes commits left local by `push=false` or a failed
  push. Before, only making another edit would send them.

### Changed

- **One less round trip per clone, pull and push** — the token is sent with the
  first request instead of after a 401. A pull from overleaf.com with nothing
  new: 605 ms → 495 ms (median of 12). Needs Git 2.46+; older Git is unaffected.
- **Responses are half the size** — tool text is no longer sent a second
  time as `structuredContent` (a 97 KB `read_file` was 194 KB on the wire).
  Clients that read `structuredContent.result` must read the text content.
- **Fresh reads no longer wait for other reads** — within
  `OVERLEAF_PULL_TTL`, a read takes only the shared lock. `read_file` behind
  in-flight git reads: ~30 ms → ~4 ms.
- **File listing skips `.git`** — `list_files` and `status_summary` no longer
  walk the object store (74 ms → 1.6 ms with 5 000 loose objects).
- **Tool annotations** — every tool advertises `title`, `readOnlyHint` and
  `destructiveHint`, so clients can auto-approve and parallelize reads.

### Fixed

- **Rejected pushes were reported as success.** All five write tools now
  return an error saying the change is not on Overleaf.
- **A push that collided with an edit on Overleaf blocked all later writes.**
  The rejected commit is now undone, so the edit can be retried.
- **An unpushed commit could block a project for good.** After `push=False` or
  a push that failed on the network, any edit on Overleaf made every later pull
  and push fail. Unpushed commits are now replayed on top. If they conflict,
  they are kept on a local `overleaf-mcp-unpushed-*` branch, and the response
  says so.
- **`update_section` could break or delete LaTeX.** Updating the last section
  removed `\end{document}`; a title with nested braces lost its closing brace;
  and `\section[short]{title}` was not seen as a section, so updating the one
  before it erased it. Headings in comments and code listings are no longer
  listed.
- `list_files` and `status_summary` reported no files when the cache path
  contained a dot directory, as the MCPB bundle's default does.

- File paths must match the project's letter case. macOS and Windows opened
  `Main.tex` as `main.tex`, and the edit then added a second file on Overleaf.
- Files are read and written as UTF-8 with LF on every platform. Windows
  used its legacy code page and CRLF, garbling non-ASCII text.
- `mypy` passes again with `mcp` 2.x.

### Security

- `project_id` must be a plain ID. A path (`../x`, `/x`) opened an unrelated
  Git repo and rewrote its origin URL to one containing the token.
- File tools can no longer read or write inside `.git` (which exposed the
  auth token and allowed planting Git config), or reach a sibling clone
  whose project ID starts with the current one.
- `get_diff` rejects refs starting with `-`; `--output=<path>` could write
  any file.

---

## [1.1.1] — 2026-06-21

### Added

- **Python 3.14 CI coverage** — added `"3.14"` to the Ubuntu test matrix
  in `.github/workflows/ci.yml` so every push/PR runs against Python 3.14.
- **Python version classifiers** in `pyproject.toml` — explicitly declares
  `Programming Language :: Python :: 3.10` through `3.14` so PyPI and
  packaging tools reflect the tested range.

### Maintenance

- Removed accidental commits of graphify working-state files
  (`.graphify_ast.json`, `.graphify_detect.json`, `graphify_uncached.txt`,
  `graphify-out/.graphify_python`) introduced in `eb8166d`.
- Deleted stray one-shot scripts (`extract.py`, `generate_graph.py`) and
  temp directory (`tmp_figs/`) that were never part of the package.
- Extended `.gitignore` with broader patterns (`graphify-out/.graphify_*`,
  `.graphify_*`) to prevent future build-state pollution regardless of
  file extension.

---

## [1.1.0] — 2026-04-16

The "agent-grade hardening" release. Focus: concurrency, latency,
observability, and mypy/coverage hygiene.

### Added

- **`status_summary` tool** — one-call project orientation (file inventory
  + last commit + main-doc section tree). Use this as the first tool on
  an unfamiliar project instead of three separate calls.
- **Reader-writer lock per project** — concurrent read tools (`read_file`,
  `list_files`, `get_sections`, `get_section_content`, `list_history`,
  `get_diff`, `status_summary`) now run in parallel against the same
  project. Writers keep exclusive access. Writer-priority prevents
  reader starvation under sustained read load.
- **Transient-failure retry** — one transparent retry with uniform random
  back-off on pull errors matching transient patterns (connection reset,
  HTTP 5xx, DNS hiccup, SSL handshake). Auth / ref errors skip the retry.
- **`max_bytes` guardrail on `read_file`** (default 200 000, clamped
  1 000–2 000 000). Truncation marked with `[file truncated at N bytes]`.
- **`OVERLEAF_TIMING=1`** opt-in observability — emits a structured
  `acquire_project project=... mode=... elapsed_ms=... stale=...` INFO
  log line on every tool call. Zero cost when off.
- **`OVERLEAF_STRUCTURED=1`** opt-in response envelope — appends
  `<mcp-envelope>{"ok":bool,"warnings":[...]}</mcp-envelope>` for agentic
  clients that want a parse target. Plain-text clients unaffected.
- **Shallow-clone support** — `OVERLEAF_SHALLOW_CLONE=1` + `OVERLEAF_SHALLOW_DEPTH`
  for multi-GB projects where cold-start matters more than history depth.
- **`get_diff` modes** — `unified` / `stat` / `name-only`; new `paths`
  (multi-file filter), `context_lines`, `max_output_chars` params.
- **`list_history` filters** — `since` / `until` Git date specs; hard cap
  raised to 200.
- **Dry-run + push toggles on all write tools** (`create_file`, `edit_file`,
  `rewrite_file`, `update_section`, `delete_file`).
- **Inline credential overrides on every project-aware tool** — pass
  `git_token` + `project_id` to bypass the config file per-call.
- **MCPB bundle** — `manifest.json` + `mcpb/build-mcpb.sh` + `mcpb/bootstrap.py`.
  Drag-and-drop install into Claude Desktop; embeds runtime Python deps
  (not interpreter, not git).
- **`docs/API.md`**, **`docs/ARCHITECTURE.md`**, **`docs/DEVELOPMENT.md`**,
  **`CHANGELOG.md`** — full doc set.
- **Makefile** — `make clean` (safe) and `make clean-all` (wipes `.venv`
  and `overleaf_cache/`).

### Changed

- **Module split** — monolithic `server.py` refactored into `server.py`
  (transport), `tools.py` (15 tool impls), `git_ops.py` (locking / TTL /
  async), `latex.py` (parser), `config.py` (pydantic + loader). FastMCP 3.x
  replaces hand-written JSON schemas (~500 LOC removed).
- **TTL-cached pulls** — read tools reuse a successful pull for
  `OVERLEAF_PULL_TTL` seconds (default 30). An agent exploring a project
  with multiple reads pays one round-trip per burst, not per tool call.
  Write tools always force-pull.
- **Visible staleness** — failed refresh with an existing local snapshot
  attaches a `⚠ could not refresh from Overleaf: ...` warning to the
  response instead of silently serving stale data.
- **Hard timeouts** — `OVERLEAF_GIT_TIMEOUT` (default 60s) ceiling on
  every blocking Git op via `asyncio.wait_for`. `GIT_HTTP_LOW_SPEED_LIMIT` /
  `..._TIME` act as a subprocess-level backstop.
- **Non-blocking** — all Git/subprocess work runs via `asyncio.to_thread`,
  so a slow push can't stall the MCP stdio reader.
- **`_LAST_PULL` cache key** extended from `project_id` to `(project_id,
  token_hash)` — forward-compat for multi-client HTTP transport where
  different clients hold different tokens.
- **Git user stamped at clone time**, not per-push — saves a redundant
  config-writer fsync on every commit.
- **`__version__`** bumped to `1.1.0`.

### Fixed

- **mypy `--strict` clean** (0 errors, down from 39). Two real bugs
  surfaced and fixed in the process — `GitPython`'s `Commit.message` is
  `str | bytes` and an f-string was producing literal `b'...'` text
  on bytes-returning commits.
- **`create_project` docstring** now documents the `snip_uri`-URL contract
  explicitly (Overleaf has no published REST endpoint for project
  creation; the human click is by design, not a limitation to work around).
- **`config_git_user`** no longer swallows programming errors in a bare
  `except Exception` — catches only `ConfigParser.NoOptionError` /
  `NoSectionError` as originally intended.
- **MCPB bundle** — stops stripping `*.dist-info` directories (required
  by `importlib.metadata.version()` calls in pydantic/fastmcp/mcp at
  runtime).

### Testing

- 128 tests, ~99% coverage on `src/overleaf_mcp` (up from 92 tests, 90%).
- New coverage: transport layer, stale-snapshot auth failure, rare
  pydantic paths, RW-lock semantics under contention.

---

## [1.0.0] — Initial

Initial release. 14 tools, monolithic `server.py`, raw MCP SDK,
synchronous Git, no per-project locking. Superseded by 1.1.0.
