#!/usr/bin/env bash
# One-time setup on the bridge PC, from the repository checkout:
#   cd ~/muse2api && git pull && sudo bash deploy/auto-update/install-auto-update.sh
# Installs muse2api-update (script + systemd timer), raises MUSE2API_CONCURRENCY to the ceiling (the app decides
# the real number of parallel videos from the tested accounts), then runs one update right away, which rebuilds and
# restarts the container on the current commit once no video is being made.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
owner=$(stat -c %U "$repo")
ceiling=${MUSE2API_CONCURRENCY_CEILING:-10}
env_file=/etc/muse2api.env
[ -f "$env_file" ] || { echo "$env_file is missing; set up the bridge first (docs/muse-bridge-ubuntu.md)."; exit 1; }

install -m 755 "$here/muse2api-update.sh" /usr/local/bin/muse2api-update
install -m 644 "$here/muse2api-update.service" /etc/systemd/system/muse2api-update.service
install -m 644 "$here/muse2api-update.timer" /etc/systemd/system/muse2api-update.timer
# Keep a VPN container chosen earlier (VPN_CONTAINER, see README) when re-installing; VPN_CONTAINER=name in the
# environment sets it, VPN_CONTAINER= (empty) removes it.
vpn=${VPN_CONTAINER-$(sed -n 's/^VPN_CONTAINER=//p' /etc/muse2api-update.conf 2>/dev/null | tail -1)}
cat > /etc/muse2api-update.conf <<CONF
REPO_DIR=$repo
REPO_USER=$owner
BRANCH=main
ENV_FILE=$env_file
CONF
[ -n "$vpn" ] && echo "VPN_CONTAINER=$vpn" >> /etc/muse2api-update.conf
chmod 644 /etc/muse2api-update.conf

if grep -q '^MUSE2API_CONCURRENCY=' "$env_file"; then sed -i "s/^MUSE2API_CONCURRENCY=.*/MUSE2API_CONCURRENCY=$ceiling/" "$env_file"; else echo "MUSE2API_CONCURRENCY=$ceiling" >> "$env_file"; fi
# The bridge's own updater pulls code from elsewhere; this timer replaces it.
if grep -q '^MUSE2API_UPDATER_ENABLED=' "$env_file"; then sed -i 's/^MUSE2API_UPDATER_ENABLED=.*/MUSE2API_UPDATER_ENABLED=0/' "$env_file"; else echo "MUSE2API_UPDATER_ENABLED=0" >> "$env_file"; fi

# Force one deployment of the current commit so the new concurrency and code take effect.
rm -f /var/lib/muse2api-update/deployed /var/lib/muse2api-update/failed
systemctl daemon-reload
systemctl enable --now muse2api-update.timer
echo "Running the first update (it waits for the bridge to be idle; build takes a few minutes)..."
systemctl start muse2api-update.service || true
journalctl -u muse2api-update -n 20 --no-pager
echo
echo "Timer: $(systemctl is-active muse2api-update.timer). Logs: journalctl -u muse2api-update -f"
