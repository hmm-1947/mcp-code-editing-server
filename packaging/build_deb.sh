#!/usr/bin/env bash
# Builds the Linux .deb. Run ON Linux (PyInstaller cannot cross-compile):
#   bash packaging/build_deb.sh [version]
# Output: packaging/installer_output/cody-mcp-server_<version>_<arch>.deb
set -euo pipefail

VERSION="${1:-1.0.0}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

bash packaging/build_linux.sh "$VERSION"

case "$(uname -m)" in
  x86_64) DARCH=amd64 ;;
  aarch64) DARCH=arm64 ;;
  *) DARCH="$(dpkg --print-architecture)" ;;
esac

PKG="$ROOT/packaging/build/deb"
rm -rf "$PKG"
mkdir -p "$PKG/DEBIAN" "$PKG/opt" "$PKG/usr/bin"
cp -R packaging/dist_app/CodyMCPServer "$PKG/opt/CodyMCPServer"
ln -s /opt/CodyMCPServer/cody-server "$PKG/usr/bin/cody-server"

cat > "$PKG/DEBIAN/control" <<CTRL
Package: cody-mcp-server
Version: $VERSION
Section: devel
Priority: optional
Architecture: $DARCH
Maintainer: Joshua <noreply@rnaserver.me>
Description: Cody MCP Server
 An MCP server that lets a connected LLM read, edit and run code on this machine
 through a single tool.
CTRL

mkdir -p packaging/installer_output
OUT="packaging/installer_output/cody-mcp-server_${VERSION}_${DARCH}.deb"
rm -f "$OUT"
dpkg-deb --build --root-owner-group "$PKG" "$OUT"
echo "Done: $OUT"
