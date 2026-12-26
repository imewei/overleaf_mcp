#!/usr/bin/env python3
"""Overleaf MCP Server — transport layer (FastMCP 3.x).

This module is deliberately tiny. It:

  1. Instantiates a :class:`fastmcp.FastMCP` server.
  2. Registers each function in :data:`overleaf_mcp.tools.TOOLS` as an MCP
     tool via ``@mcp.tool`` — schema inferred from the function's
     ``Annotated[..., Field(...)]`` signature and docstring.
  3. Runs stdio in :func:`main`.

All business logic lives in:

  * :mod:`~overleaf_mcp.config`  — pydantic models + config file loading
  * :mod:`~overleaf_mcp.latex`   — pure LaTeX section parsing
  * :mod:`~overleaf_mcp.git_ops` — git + async + per-project locking
  * :mod:`~overleaf_mcp.tools`   — the 17 tool implementations

Framework swap (raw MCP SDK → FastMCP) removed ~500 LOC of hand-written
JSON schema boilerplate. All schemas are now derived from type hints.
"""

from __future__ import annotations

import mcp.types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from . import __version__
from .git_ops import ERROR_PREFIXES, add_envelope
from .tools import TOOLS

# Clients that load tools on demand see only this and the tool names at first.
_INSTRUCTIONS = """\
Read and edit Overleaf LaTeX projects (papers, theses, manuscripts) over Git: \
list, read, create, edit and delete .tex and .bib files, view history and \
diffs, and sync with Overleaf.

- Edits are committed and pushed to Overleaf at once. push=false only commits; \
dry_run=true only previews.
- edit_files makes several edits in one commit and one push, much faster than \
repeated edit_file calls.
- get_sections and get_section_content read one part of a long document.
- "could not refresh from Overleaf" in a reply means its content may be out of date.
- push_pending sends commits that have not reached Overleaf.
- list_projects gives the names that project_name accepts.
"""


def _warnings(text: str) -> list[str]:
    return [f"⚠ {warning}" for warning in text.split("\n\n⚠ ")[1:]]


class _FinishReply(Middleware):
    """Add a missing envelope, and mark error text as an MCP error, not a success."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            result = await call_next(context)
        except ToolError as e:
            raise ToolError(add_envelope(str(e), _warnings(str(e)), failed=True)) from e
        block = result.content[0] if result.content else None
        if not isinstance(block, mt.TextContent):
            return result
        text = block.text
        if not text.endswith("</mcp-envelope>"):  # tools that don't use ToolContext.wrap()
            text = add_envelope(text, _warnings(text))
        if text.startswith(ERROR_PREFIXES):
            raise ToolError(text)
        return result if text == block.text else ToolResult(content=text)


# MCP server instance. FastMCP's ``@mcp.tool`` decorator reads each
# registered function's signature + docstring and auto-generates the
# ``tools/list`` response that Claude and other MCP clients consume.
mcp: FastMCP = FastMCP(
    "overleaf-mcp",
    instructions=_INSTRUCTIONS,
    version=__version__,
    middleware=[_FinishReply()],
)

# Clients use these hints to auto-approve reads and run them in parallel.
# A tool listed in neither set is advertised as destructive (the safe default).
_READ_ONLY = {
    "create_project",  # only builds a URL; the user creates the project
    "list_projects",
    "list_files",
    "read_file",
    "get_sections",
    "get_section_content",
    "list_history",
    "get_diff",
    "status_summary",
}
_ADDITIVE = {"create_file", "sync_project"}

# Register every tool. We do this at import time (not lazily) so the
# server is fully populated the moment ``mcp`` is accessed — matching
# the behaviour of the old hand-written list_tools() coroutine.
#
# output_schema=None: every tool returns plain text. Left to infer, FastMCP
# would send that text a second time as structuredContent, doubling responses.
for _name, _fn in TOOLS.items():
    mcp.tool(
        name=_name,
        output_schema=None,
        annotations={
            "title": _name.replace("_", " ").capitalize(),
            "readOnlyHint": _name in _READ_ONLY,
            "destructiveHint": _name not in _READ_ONLY | _ADDITIVE,
        },
    )(_fn)


def main() -> None:
    """Run the MCP server on stdio."""
    # The banner looks for a newer FastMCP on PyPI, which can delay startup by 2 s.
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
