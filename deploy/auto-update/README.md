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

Anyone who can push to `main` can change the code running on the PC: keep push access limited and use 2FA.
