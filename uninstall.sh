#!/usr/bin/env bash
# Remove the bridge installed by install.sh. First undoes the ~/.claude changes
# (when integrate was used), then removes the files. Credentials and the
# integration backup are kept unless --purge is passed.
set -euo pipefail

PREFIX="${PREFIX:-$HOME/.local}"
BINDIR="$PREFIX/bin"
LIBDIR="$PREFIX/lib/claude-code-workbuddy"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

if [ -x "$BINDIR/wbctl" ]; then
  "$BINDIR/wbctl" deintegrate 2>/dev/null || echo "uninstall.sh: deintegrate skipped (nothing to undo)"
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user disable --now wb-bridge.service 2>/dev/null || true
fi
rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/wb-bridge.service"
command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload 2>/dev/null || true

rm -f "$BINDIR/wbctl" "$BINDIR/claude-wb"
rm -rf "$LIBDIR"

if [ "$PURGE" = "1" ]; then
  rm -rf "${WORKBUDDY_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/claude-code-workbuddy}"
  echo "removed binaries, service, credentials and integration state"
else
  echo "removed binaries and service (credentials and backups kept; use --purge to delete)"
fi
