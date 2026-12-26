"""Transport-layer tests for server.py.

These tests exercise the FastMCP registration loop and main() without
spawning a stdio subprocess — a full end-to-end smoke test would require
pipe plumbing that isn't worth ~8 LOC of transport code. Instead we:

  1. Verify that importing server registers every tool from TOOLS. This
     catches regressions like "someone added a tool to TOOLS but the
     loop was reordered and skipped it".
  2. Verify main() delegates to mcp.run() without the startup banner.
  3. Verify what clients see: annotations, instructions, version, errors.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import Client

from overleaf_mcp import __version__, git_ops, server
from overleaf_mcp.tools import TOOLS


def test_every_tool_in_registry_is_registered_on_mcp():
    """server.mcp must expose every function in TOOLS — no silent drops."""
    registered = {t.name for t in asyncio.run(server.mcp._list_tools())}
    expected = set(TOOLS.keys())
    assert registered == expected, (
        f"Registration drift — in TOOLS but not on mcp: {expected - registered}; "
        f"on mcp but not in TOOLS: {registered - expected}"
    )


def test_text_is_sent_once_and_every_tool_is_annotated():
    """Guards response size: a structured copy of the text doubles every reply."""

    async def _run():
        async with Client(server.mcp) as client:
            return await client.list_tools(), await client.call_tool("list_projects", {})

    tools, result = asyncio.run(_run())
    assert result.structured_content is None
    hints = {t.name: t.annotations.model_dump(by_alias=True) for t in tools}
    assert all(h["title"] for h in hints.values())
    assert {n for n, h in hints.items() if h["destructiveHint"]} == {
        "edit_file",
        "edit_files",
        "push_pending",
        "rewrite_file",
        "update_section",
        "delete_file",
    }
    writes = {"create_file", "sync_project"}
    assert {
        n for n, h in hints.items() if not h["readOnlyHint"] and not h["destructiveHint"]
    } == writes


def test_main_delegates_to_mcp_run(monkeypatch: pytest.MonkeyPatch):
    """main() must call mcp.run() without the banner, which waits for PyPI.

    We stub mcp.run so the test doesn't actually open stdio — the point
    of the test is to verify the one-line body of main(), not to run a
    live server.
    """
    calls: list[tuple] = []
    monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: calls.append((a, kw)))
    server.main()
    assert calls == [((), {"show_banner": False})]


def test_server_introduces_itself():
    """Claude Code cuts instructions at 4,096 characters (2,048 in older versions)."""
    assert server.mcp.version == __version__
    assert server.mcp.instructions and len(server.mcp.instructions) < 2048
    named = {n for n in TOOLS if n in server.mcp.instructions}
    assert {"edit_files", "push_pending", "list_projects"} <= named


@pytest.mark.parametrize(
    ("text", "is_error"),
    [
        ("Error: File 'a.tex' not found", True),
        ("Error syncing: no network", True),
        ("Error getting diff: bad ref", True),
        ("Content of 'a.tex':\n\nError: a line of the document", False),
        ("Edited 'a.tex'\n\n⚠ could not refresh from Overleaf: timeout", False),
    ],
)
def test_error_text_is_flagged_and_unchanged(
    monkeypatch: pytest.MonkeyPatch, text: str, is_error: bool
):
    async def _run():
        async with Client(server.mcp) as client:
            return await client.call_tool("list_projects", {}, raise_on_error=False)

    async def fake_call(self, context, call_next):
        return server.ToolResult(content=text)

    # Runs inside the error middleware, in place of the tool.
    inner = type("_Fake", (server.Middleware,), {"on_call_tool": fake_call})()
    monkeypatch.setattr(server.mcp, "middleware", [*server.mcp.middleware, inner])
    result = asyncio.run(_run())
    assert (result.is_error, result.content[0].text) == (is_error, text)
    assert text.startswith(git_ops.ERROR_PREFIXES) is is_error


@pytest.mark.parametrize(
    ("text", "ok", "warnings"),
    [
        ("Synced project 'p'", True, []),
        ("Synced project 'p'\n\n⚠ changes were stashed", False, ["⚠ changes were stashed"]),
        ("Error syncing: offline", False, []),
    ],
)
def test_every_reply_has_one_envelope(
    monkeypatch: pytest.MonkeyPatch, text: str, ok: bool, warnings: list[str]
):
    """sync_project, list_projects and create_project don't use ToolContext.wrap()."""
    monkeypatch.setenv("OVERLEAF_STRUCTURED", "1")
    wrapped = git_ops.add_envelope(text, warnings)

    async def _run(reply: str) -> str:
        async def fake_call(self, context, call_next):
            return server.ToolResult(content=reply)

        inner = type("_Fake", (server.Middleware,), {"on_call_tool": fake_call})()
        monkeypatch.setattr(server.mcp, "middleware", [finish, inner])
        async with Client(server.mcp) as client:
            result = await client.call_tool("list_projects", {}, raise_on_error=False)
        return result.content[0].text

    finish = server._FinishReply()
    expected = json.dumps({"ok": ok, "warnings": warnings})
    assert wrapped == f"{text}\n\n<mcp-envelope>{expected}</mcp-envelope>"
    assert asyncio.run(_run(text)) == wrapped
    assert asyncio.run(_run(wrapped)) == wrapped


def test_raised_error_has_an_envelope(monkeypatch: pytest.MonkeyPatch):
    async def _run() -> str:
        async with Client(server.mcp) as client:
            args = {"file_path": "x", "project_id": "..", "git_token": "t"}
            result = await client.call_tool("read_file", args, raise_on_error=False)
        assert result.is_error
        return result.content[0].text

    monkeypatch.delenv("OVERLEAF_STRUCTURED", raising=False)
    plain = asyncio.run(_run())
    assert "Invalid project ID" in plain and "envelope" not in plain
    monkeypatch.setenv("OVERLEAF_STRUCTURED", "1")
    envelope = '<mcp-envelope>{"ok": false, "warnings": []}</mcp-envelope>'
    assert asyncio.run(_run()) == f"{plain}\n\n{envelope}"


def test_raised_error_keeps_its_warnings_in_the_envelope(monkeypatch: pytest.MonkeyPatch):
    async def fake_call(self, context, call_next):
        raise server.ToolError("No such path\n\n⚠ changes were stashed")

    async def _run() -> str:
        async with Client(server.mcp) as client:
            result = await client.call_tool("list_projects", {}, raise_on_error=False)
        return result.content[0].text

    inner = type("_Fake", (server.Middleware,), {"on_call_tool": fake_call})()
    monkeypatch.setattr(server.mcp, "middleware", [*server.mcp.middleware, inner])
    monkeypatch.setenv("OVERLEAF_STRUCTURED", "1")
    envelope = asyncio.run(_run()).split("<mcp-envelope>")[1].removesuffix("</mcp-envelope>")
    assert json.loads(envelope) == {"ok": False, "warnings": ["⚠ changes were stashed"]}
