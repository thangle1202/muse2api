# Automatic updates for a Docker-run bridge

`muse2api-update.timer` checks this repository every 5 minutes. When `main` has a new commit it builds a new
image while the old container keeps running, waits until no video task is queued or processing, swaps the
container (same name, port, `muse2api-data` volume and `/etc/muse2api.env`), and checks `/admin/status`.
If the new container does not answer, the previous image and commit are restored and that commit is skipped
until a newer one arrives. A commit whose build fails is skipped the same way.

Install once, from the checkout:

```bash
cd ~/muse2api && git pull && sudo bash deploy/auto-update/install-auto-update.sh
```

The installer also sets `MUSE2API_CONCURRENCY` to 10 (override with `MUSE2API_CONCURRENCY_CEILING=n`) and keeps
the built-in updater off. Logs: `journalctl -u muse2api-update -f`. Pause: `sudo systemctl stop muse2api-update.timer`.

## Bridge behind a VPN container

To send the bridge (and its Chrome) through a VPN without touching the rest of the PC, run a VPN container that
publishes the bridge port, e.g. gluetun with Surfshark WireGuard in Canada:

```bash
sudo docker run -d --name vpn-ca --restart unless-stopped --cap-add=NET_ADMIN --device /dev/net/tun -p 127.0.0.1:18610:18610 --env-file /etc/surfshark-ca.env qmcgaw/gluetun
```

(`/etc/surfshark-ca.env`, root only: `VPN_SERVICE_PROVIDER=surfshark`, `VPN_TYPE=wireguard`,
`WIREGUARD_PRIVATE_KEY=...`, `WIREGUARD_ADDRESSES=10.14.0.2/16`, `SERVER_COUNTRIES=Canada`,
`FIREWALL_INPUT_PORTS=18610`.) Then add `VPN_CONTAINER=vpn-ca` to `/etc/muse2api-update.conf`: every swap starts the
bridge with `--network container:vpn-ca` instead of `-p 127.0.0.1:18610:18610`. Re-running the installer keeps the
setting. If the VPN container is restarted, restart `muse2api` too (it shares that container's network).

Anyone who can push to `main` can change the code running on the PC: keep push access limited and use 2FA.
