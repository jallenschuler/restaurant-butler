#!/usr/bin/env bash
#
# Install / manage the restaurant-butler systemd user service.
#
# The butler runs as a long-lived daemon (not a timer-triggered job).
# Docker Compose starts the container in the foreground and systemd
# keeps it alive via Restart=on-failure.
#
# Usage (run as your normal user, NOT root):
#   ./systemd/install.sh              # install and start
#   ./systemd/install.sh --remove     # stop and uninstall
#   ./systemd/install.sh --status     # show current status
#   ./systemd/install.sh --logs       # tail the journal logs
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_FILE="$SCRIPT_DIR/restaurant-butler.service"
SYSTEMD_DIR="$HOME/.config/systemd/user"
SERVICE_NAME="restaurant-butler.service"
LEGACY_SERVICE_NAME="restaurant-booker.service"
LEGACY_TIMER_NAME="restaurant-booker.timer"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Ensure user systemd directory exists
mkdir -p "$SYSTEMD_DIR"

cleanup_legacy_units() {
    # Best-effort cleanup of legacy restaurant-booker units from the pre-rename era.
    systemctl --user stop "$LEGACY_SERVICE_NAME" 2>/dev/null || true
    systemctl --user disable "$LEGACY_SERVICE_NAME" 2>/dev/null || true
    systemctl --user stop "$LEGACY_TIMER_NAME" 2>/dev/null || true
    systemctl --user disable "$LEGACY_TIMER_NAME" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$LEGACY_SERVICE_NAME" "$SYSTEMD_DIR/$LEGACY_TIMER_NAME"
    rm -f "$SYSTEMD_DIR/default.target.wants/$LEGACY_SERVICE_NAME" \
          "$SYSTEMD_DIR/timers.target.wants/$LEGACY_TIMER_NAME"
    systemctl --user reset-failed "$LEGACY_SERVICE_NAME" 2>/dev/null || true
}

# ── Remove ────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--remove" ]]; then
    echo "Stopping and removing restaurant-butler service..."
    systemctl --user stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl --user disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$SERVICE_NAME"
    rm -f "$SYSTEMD_DIR/default.target.wants/$SERVICE_NAME"

    # If a legacy unit is still around, remove it too to avoid confusion.
    cleanup_legacy_units

    systemctl --user daemon-reload
    echo "Done — service removed."
    exit 0
fi

# ── Status ────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--status" ]]; then
    systemctl --user status "$SERVICE_NAME" --no-pager || true
    exit 0
fi

# ── Logs ──────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--logs" ]]; then
    journalctl --user -u "$SERVICE_NAME" -f --no-pager
    exit 0
fi

# ── Install / Update ─────────────────────────────────────────────────
echo "Installing restaurant-butler systemd user service..."

# Clean up any legacy booker units before installing the butler.
cleanup_legacy_units

# Remove legacy timer if present
systemctl --user stop restaurant-butler.timer 2>/dev/null || true
systemctl --user disable restaurant-butler.timer 2>/dev/null || true
rm -f "$SYSTEMD_DIR/restaurant-butler.timer"
rm -f "$SYSTEMD_DIR/timers.target.wants/restaurant-butler.timer"

# Install the service unit, updating WorkingDirectory to match this repo location.
sed "s|^WorkingDirectory=.*|WorkingDirectory=$REPO_DIR|" "$SERVICE_FILE" > "$SYSTEMD_DIR/$SERVICE_NAME"

# Reload, enable (auto-start on login), and start
systemctl --user daemon-reload
systemctl --user enable "$SERVICE_NAME"
systemctl --user start "$SERVICE_NAME"

echo ""
echo "Service installed and started."
echo ""
systemctl --user status "$SERVICE_NAME" --no-pager || true
echo ""
echo "Useful commands:"
echo "  systemctl --user status  $SERVICE_NAME"
echo "  systemctl --user restart $SERVICE_NAME"
echo "  systemctl --user stop    $SERVICE_NAME"
echo "  journalctl --user -u $SERVICE_NAME -f"
echo ""
echo "To keep the service running after logout:"
echo "  loginctl enable-linger \$(whoami)"
