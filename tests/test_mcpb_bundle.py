"""Checks for the Claude Desktop bundle (``manifest.json`` + ``mcpb/build-mcpb.sh``)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from overleaf_mcp import __version__
from overleaf_mcp.tools import TOOLS

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((REPO_ROOT / "manifest.json").read_text(encoding="utf-8"))
BUNDLE = REPO_ROOT / "dist" / f"overleaf-mcp-{__version__}.mcpb"


def test_manifest_matches_the_package():
    assert MANIFEST["version"] == __version__
    assert MANIFEST["server"]["type"] == "uv"  # vendored wheels fit only the builder's Python
    assert (REPO_ROOT / MANIFEST["server"]["entry_point"]).is_file()
    # Without a default, a blank field reaches the server as "${user_config.<name>}".
    assert all("default" in field for field in MANIFEST["user_config"].values())


def test_blank_path_settings_use_the_defaults():
    """A blank field arrives as "", and Path("") is the current folder."""
    code = "from overleaf_mcp import config; print(config.CONFIG_FILE, config.TEMP_DIR)"
    env = os.environ | {"OVERLEAF_CONFIG_FILE": "", "OVERLEAF_TEMP_DIR": ""}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.stdout.split() == ["overleaf_config.json", "./overleaf_cache"]


@pytest.mark.skipif(
    not BUNDLE.is_file() or shutil.which("uv") is None,
    reason="Needs uv and a bundle built with mcpb/build-mcpb.sh.",
)
def test_built_bundle_starts_with_blank_settings(tmp_path: Path):
    """Launch it like Claude Desktop does when no field is filled in."""
    root = tmp_path / "bundle"
    with zipfile.ZipFile(BUNDLE) as zf:
        zf.extractall(root)
    config = MANIFEST["server"]["mcp_config"]
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "")}
    env |= dict.fromkeys(config["env"], "")
    args = [arg.replace("${__dirname}", str(root)) for arg in config["args"]]

    async def _run():
        async with Client(StdioTransport(config["command"], args, env=env)) as client:
            return await client.list_tools(), await client.call_tool("list_projects", {})

    tools, projects = asyncio.run(_run())
    assert {t.name for t in tools} == set(TOOLS)
    assert "No projects configured" in projects.content[0].text
