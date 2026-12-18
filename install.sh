#!/usr/bin/env bash
set -euo pipefail

PREFIX="${PREFIX:-/usr/local/bin}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${SCRIPT_DIR}/safe-shutdown"
SHUTDOWN_DST="${PREFIX}/safe-shutdown"
REBOOT_DST="${PREFIX}/safe-reboot"

usage() {
  cat <<EOF
Usage: sudo ./install.sh [--uninstall]

Options:
  --uninstall   Remove safe-shutdown and safe-reboot from ${PREFIX}
  -h, --help    Show this help message

Environment:
  PREFIX        Target directory (default: /usr/local/bin)
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

if [[ "$EUID" -ne 0 ]]; then
  echo "Error: root privileges required. Run with 'sudo ./install.sh'." >&2
  exit 1
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$REBOOT_DST" "$SHUTDOWN_DST"
  echo "Removed ${SHUTDOWN_DST} and ${REBOOT_DST}."
  exit 0
fi

if [[ -n "${1:-}" ]]; then
  echo "Error: unknown option '$1'" >&2
  usage >&2
  exit 2
fi

if [[ ! -f "$SRC" ]]; then
  echo "Error: source script not found at ${SRC}" >&2
  exit 1
fi

install -d -m 0755 "$PREFIX"
install -m 0755 -o root -g root "$SRC" "$SHUTDOWN_DST"
ln -sfn "safe-shutdown" "$REBOOT_DST"

echo "Installed:"
echo "  ${SHUTDOWN_DST}"
echo "  ${REBOOT_DST} -> safe-shutdown"
echo ""
echo "Verify safely with:"
echo "  safe-shutdown --dry-run"
echo "  safe-reboot --dry-run quick"
