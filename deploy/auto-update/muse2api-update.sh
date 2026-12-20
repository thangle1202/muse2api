#!/usr/bin/env bash
# Keeps the muse2api Docker container on the latest commit of this repository's branch.
# Run by muse2api-update.timer every few minutes (as root, for Docker). Each run:
#   1. fetches the branch; fast-forwards the checkout when it is behind;
#   2. if the deployed commit differs from the checkout, builds a candidate image while the old container keeps
#      serving;
#   3. waits until the bridge has no queued or processing video task, then swaps containers;
#   4. checks the new container answers /admin/status; otherwise restores the previous image and commit.
# Accounts live in the muse2api-data volume and survive every swap. The key is read from the env file and is never
# printed. Settings: /etc/muse2api-update.conf (see install-auto-update.sh).
set -euo pipefail

CONF=${MUSE2API_UPDATE_CONF:-/etc/muse2api-update.conf}
[ -f "$CONF" ] && . "$CONF"
REPO_DIR=${REPO_DIR:-/home/admin1/muse2api}
REPO_USER=${REPO_USER:-admin1}
BRANCH=${BRANCH:-main}
ENV_FILE=${ENV_FILE:-/etc/muse2api.env}
STATE_DIR=${STATE_DIR:-/var/lib/muse2api-update}
CONTAINER=${CONTAINER:-muse2api}
IMAGE=${IMAGE:-muse2api}
PORT=${PORT:-18610}
DOCKER=${DOCKER:-docker}
STALE_SECONDS=${STALE_SECONDS:-1800}   # a task "processing" longer than this is stuck and does not block updates
HEALTH_WAIT=${HEALTH_WAIT:-90}
LOCK_FILE=${LOCK_FILE:-/run/lock/muse2api-update.lock}

log(){ echo "muse2api-update: $*"; }
as_user(){ if [ "$(id -un)" = "$REPO_USER" ]; then "$@"; else runuser -u "$REPO_USER" -- "$@"; fi; }
git_repo(){ as_user git -C "$REPO_DIR" "$@"; }

exec 9>"$LOCK_FILE"
flock -n 9 || { log "another run is in progress"; exit 0; }
mkdir -p "$STATE_DIR"

# Bridge calls use python3 (not curl: Ubuntu's snap curl cannot read the script's temporary files). The key is
# read from the env file inside python and never appears on a command line or in the log.
BRIDGE_BASE=${BRIDGE_BASE:-http://127.0.0.1:$PORT}
# Prints the HTTP status of a bridge admin GET (000 when unreachable); the body goes to $2 when given.
bridge(){
  python3 - "$BRIDGE_BASE$1" "$ENV_FILE" "${2:-}" <<'PY'
import sys, urllib.request, urllib.error
url, env, out = sys.argv[1], sys.argv[2], sys.argv[3]
key = ""
for line in open(env):
    if line.startswith("MUSE2API_KEY="): key = line.split("=", 1)[1].strip()
req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
try:
    with urllib.request.urlopen(req, timeout=15) as r: code, body = r.status, r.read()
except urllib.error.HTTPError as e: code, body = e.code, b""
except Exception: code, body = 0, b""
if out: open(out, "wb").write(body)
print(f"{code:03d}")
PY
}

# Number of queued/processing video tasks (stuck ones ignored); "unknown" when the bridge cannot be read.
busy_tasks(){
  local body n; body=$(mktemp)
  if [ "$(bridge '/admin/tasks?limit=50' "$body")" != 200 ]; then rm -f "$body"; echo unknown; return; fi
  n=$(python3 - "$body" "$STALE_SECONDS" <<'PY' 2>/dev/null || true
import json, sys, time
data = json.load(open(sys.argv[1])); stale = float(sys.argv[2]); now = time.time()
tasks = data.get("tasks", data) if isinstance(data, dict) else data
print(sum(1 for t in tasks if t.get("status") in ("queued", "processing") and now - float(t.get("created_at") or now) < stale))
PY
)
  rm -f "$body"
  case "$n" in ''|*[!0-9]*) echo unknown;; *) echo "$n";; esac
}

run_container(){ # $1 = image tag
  "$DOCKER" rm -f "$CONTAINER" >/dev/null 2>&1 || true
  # VPN_CONTAINER (e.g. vpn-ca, a gluetun container that publishes 127.0.0.1:$PORT) routes the bridge and its Chrome
  # through that VPN; unset keeps the plain published port.
  local net=(-p "127.0.0.1:$PORT:$PORT")
  [ -n "${VPN_CONTAINER:-}" ] && net=(--network "container:$VPN_CONTAINER")
  "$DOCKER" run -d --name "$CONTAINER" --restart unless-stopped "${net[@]}" \
    -v muse2api-data:/app/data --shm-size=1g --env-file "$ENV_FILE" "$1" >/dev/null
}

healthy(){
  local waited=0
  while [ "$waited" -lt "$HEALTH_WAIT" ]; do
    [ "$(bridge /admin/status)" = 200 ] && return 0
    sleep 3; waited=$((waited+3))
  done
  return 1
}

# 1. Fetch; fast-forward only (local edits or a diverged branch stop the updater instead of being overwritten).
git_repo fetch -q origin "$BRANCH"
head=$(git_repo rev-parse HEAD); target=$(git_repo rev-parse "origin/$BRANCH")
# A commit that already failed its health check is not tried again; the next commit is.
[ "$(cat "$STATE_DIR/failed" 2>/dev/null || true)" = "$target" ] && exit 0
if [ "$head" != "$target" ]; then
  if ! git_repo merge -q --ff-only "origin/$BRANCH"; then log "checkout cannot fast-forward to origin/$BRANCH; fix it by hand"; exit 1; fi
  log "checkout moved ${head:0:7} -> ${target:0:7}"
fi
deployed=$(cat "$STATE_DIR/deployed" 2>/dev/null || true)
[ "$deployed" = "$target" ] && exit 0

# 2. Build while the old container keeps serving.
log "building ${target:0:7} (deployed: ${deployed:0:7})"
if ! "$DOCKER" build -q -t "$IMAGE:candidate" "$REPO_DIR" >/dev/null; then
  echo "$target" > "$STATE_DIR/failed"
  log "build failed; the running container is unchanged (this commit is skipped until a newer one)"; exit 1
fi

# 3. Swap only while the bridge is idle (a container restart would break a clip in progress).
busy=$(busy_tasks)
if [ "$busy" != 0 ] && [ "$busy" != unknown ]; then log "bridge busy ($busy task(s)); will retry on the next run"; exit 0; fi
if [ "$busy" = unknown ] && "$DOCKER" inspect "$CONTAINER" >/dev/null 2>&1 && [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER")" = true ]; then
  log "bridge is running but did not answer; will retry on the next run"; exit 0
fi
"$DOCKER" image inspect "$IMAGE:latest" >/dev/null 2>&1 && "$DOCKER" tag "$IMAGE:latest" "$IMAGE:previous"
run_container "$IMAGE:candidate"

# 4. Health check, or roll back.
if healthy; then
  "$DOCKER" tag "$IMAGE:candidate" "$IMAGE:latest"
  echo "$target" > "$STATE_DIR/deployed"
  log "deployed ${target:0:7}"
else
  log "new container did not answer /admin/status; rolling back"
  if "$DOCKER" image inspect "$IMAGE:previous" >/dev/null 2>&1; then run_container "$IMAGE:previous"; fi
  # Pin the checkout to what was running so the next run does not retry the broken commit in a loop.
  echo "$target" > "$STATE_DIR/failed"
  if [ -n "$deployed" ]; then git_repo reset -q --hard "$deployed"; fi
  exit 1
fi
