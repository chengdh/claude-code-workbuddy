#!/usr/bin/env bash
# Install the Claude Code x WorkBuddy bridge into the current user's prefix.
#
#   ./install.sh                 # ~/.local + systemd user service + integrate
#   ./install.sh --profile-only  # only write a standalone profile (claude-wb),
#                                # leave ~/.claude/settings.json untouched
#   ./install.sh --no-service    # files only, no systemd unit
#   ./install.sh --start         # also start the service right away
#   PREFIX=/usr ./install.sh     # system prefix (run with sudo)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
BINDIR="$PREFIX/bin"
LIBDIR="$PREFIX/lib/claude-code-workbuddy"

SERVICE_MODE=install
MODE=integrate
START=0
for arg in "$@"; do
  case "$arg" in
    --no-service) SERVICE_MODE=skip ;;
    --profile-only) MODE=profile ;;
    --start) START=1 ;;
    -h|--help)
      sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "install.sh: unknown option $arg" >&2; exit 2 ;;
  esac
done

need() { command -v "$1" >/dev/null 2>&1 || { echo "install.sh: missing $1" >&2; exit 1; }; }
need python3

if [ "$(python3 -c 'import sys; print(int(sys.version_info >= (3, 9)))')" != "1" ]; then
  echo "install.sh: python 3.9 or newer is required" >&2
  exit 1
fi

echo "==> installing files into $PREFIX"
install -d "$BINDIR" "$LIBDIR"
install -m 0755 "$ROOT/src/wb_bridge.py" "$LIBDIR/wb_bridge.py"
install -m 0755 "$ROOT/src/wbctl.py"    "$BINDIR/wbctl"
install -m 0755 "$ROOT/bin/claude-wb"   "$BINDIR/claude-wb"

if [ "$MODE" = "integrate" ]; then
  echo "==> wiring Claude Code through the bridge"
  "$BINDIR/wbctl" integrate
else
  echo "==> writing standalone Claude Code profile"
  "$BINDIR/wbctl" settings
fi

if [ "$SERVICE_MODE" = "install" ]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    echo "==> installing systemd user service"
    "$BINDIR/wbctl" service install
    "$BINDIR/wbctl" service enable
    # enable --now does not reload an already-running unit, so pick up new code.
    "$BINDIR/wbctl" restart >/dev/null 2>&1 || true
  else
    echo "==> systemd user instance not available; start manually with: wbctl start"
  fi
fi

if [ "$START" = "1" ]; then
  "$BINDIR/wbctl" restart || true
fi

case ":$PATH:" in
  *":$BINDIR:"*) ;;
  *) echo
     echo "NOTE: $BINDIR is not on your PATH. Add:"
     echo "      export PATH=\"$BINDIR:\$PATH\"" ;;
esac

if [ "$MODE" = "integrate" ]; then
  cat <<EOF

Installed and integrated. Next steps:

  wbctl login          # sign in to WorkBuddy in a browser
  claude               # /model now lists WorkBuddy and your previous models
  wbctl status         # credential, service, bridge and integration state
  wbctl deintegrate    # undo the ~/.claude/settings.json changes

Your previous settings file was backed up next to it.
EOF
else
  cat <<EOF

Installed. Next steps:

  wbctl login          # sign in to WorkBuddy in a browser
  claude-wb            # run Claude Code through the standalone profile
  wbctl status         # credential, service and bridge health

Plain 'claude' is left untouched.
EOF
fi
