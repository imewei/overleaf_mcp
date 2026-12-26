#!/usr/bin/env bash
# Build dist/overleaf-mcp-<version>.mcpb, a single file that users drag onto
# Claude Desktop. It holds the source and a lock file, no dependencies: compiled
# ones only fit one Python version and platform, so Claude Desktop installs them
# with its own copy of uv, which also downloads Python if needed.
#
# Needs uv and npx here, and git on the user's machine.
#
# Usage:
#   ./mcpb/build-mcpb.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

VERSION="$(uv version --short)"
STAGE="$REPO_ROOT/build/mcpb"
DIST="$REPO_ROOT/dist"

echo ">> Staging at $STAGE"
rm -rf "$STAGE"
mkdir -p "$STAGE/src" "$DIST"
cp manifest.json pyproject.toml README.md "$STAGE/"
cp -r src/overleaf_mcp "$STAGE/src/"
find "$STAGE/src" -type d -name '__pycache__' -prune -exec rm -rf {} +

# uv.lock is not in Git: keep the versions tested here if there is one.
if [ -f uv.lock ]; then cp uv.lock "$STAGE/"; fi
uv lock --directory "$STAGE"

echo ">> Packing dist/overleaf-mcp-${VERSION}.mcpb"
npx --yes @anthropic-ai/mcpb validate "$STAGE/manifest.json"
npx --yes @anthropic-ai/mcpb pack "$STAGE" "$DIST/overleaf-mcp-${VERSION}.mcpb"

echo "Done: drag $DIST/overleaf-mcp-${VERSION}.mcpb onto Claude Desktop."
