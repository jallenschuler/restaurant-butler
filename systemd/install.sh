#!/usr/bin/env bash
#
# Install / manage the restaurant-booker systemd user service.
#
# The booker runs as a long-lived daemon (not a timer-triggered job).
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
SERVICE_FILE="$SCRIPT_DIR/restaurant-booker.service"
SYSTEMD_DIR="$HOME/.config/systemd/user"
SERVICE_NAME="restaurant-booker.service"

# Ensure user systemd directory exists
mkdir -p "$SYSTEMD_DIR"

# ── Remove ────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--remove" ]]; then
    echo "Stopping and removing restaurant-booker service..."
    systemctl --user stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl --user disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$SERVICE_NAME"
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
echo "Installing restaurant-booker systemd user service..."

# Remove legacy timer if present
systemctl --user stop restaurant-booker.timer 2>/dev/null || true
systemctl --user disable restaurant-booker.timer 2>/dev/null || true
rm -f "$SYSTEMD_DIR/restaurant-booker.timer"

# Copy the service unit
cp "$SERVICE_FILE" "$SYSTEMD_DIR/"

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
