#!/bin/bash
# Host-side updater for Conserve Mass Ops. Lets the "Update now" button work
# without giving the container any access to Docker.
#
# Install once with the Unraid "User Scripts" plugin:
#   Settings -> User Scripts -> Add New Script -> name: conserve-mass-updater
#   Script content:   bash /mnt/user/appdata/conserve-mass-src/update-watcher.sh
#   Schedule:         Custom ->  * * * * *     (every minute)
set -uo pipefail

APPDATA=${CMASS_APPDATA_DIR:-/mnt/user/appdata/conserve-mass}
SRC=${CMASS_SRC_DIR:-/mnt/user/appdata/conserve-mass-src}
FLAG="$APPDATA/update-requested"
LOCK=/tmp/conserve-mass-update.lock

WATCHER_VERSION=2   # 2: understands "tag=" (roll back to a specific build)

# This script runs as root and the app can write to $APPDATA. So nothing is ever written
# *into* a file there (a planted link would send the write to any file on the server): each
# file is made in a folder only root can touch and then moved into place, which replaces
# whatever is there (a link too) instead of following it.
STAGE="$SRC/.watcher"
mkdir -p "$STAGE" && chmod 700 "$STAGE" || exit 1
put() {   # put <name in appdata>: the text on stdin becomes that file
    local tmp
    tmp=$(mktemp "$STAGE/XXXXXX") || return 1
    cat > "$tmp" && chmod 644 "$tmp" && mv -fT "$tmp" "$APPDATA/$1" || { rm -f "$tmp"; return 1; }
}

# Heartbeat: tells the app the watcher is installed and running, and what it supports.
echo "watcher=$WATCHER_VERSION" | put updater-heartbeat

if [ -L "$FLAG" ]; then rm -f "$FLAG"; exit 0; fi      # a request is a plain file, never a link
[ -f "$FLAG" ] || exit 0

# Never run two updates at once.
exec 9>"$LOCK"
flock -n 9 || exit 0

# Optional exact image to switch to (rollback). Only strict tag shapes are accepted:
# the request file is written by the app, so never trust it further than that.
TAG=$(grep -E '^tag=' "$FLAG" 2>/dev/null | head -1 | cut -d= -f2- | tr -d ' \r')
if [ -n "$TAG" ] && ! [[ "$TAG" =~ ^(sha-[0-9a-f]{40}|[0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
    TAG=""
fi
rm -f "$FLAG"
started=$(date -Iseconds)
printf 'result=running\nstarted=%s\n' "$started" | put update-status

if bash "$SRC/update.sh" ${TAG:+"$TAG"} > "$STAGE/last.log" 2>&1; then result=ok; else result=failed; fi
put update-last.log < "$STAGE/last.log"

CONTAINER=${CMASS_CONTAINER:-}
if [ -z "$CONTAINER" ]; then                 # asked of each running container: `docker ps` may show a bare image id
    for n in $(docker ps --format '{{.Names}}' 2>/dev/null); do
        case "$(docker inspect --format '{{.Config.Image}}' "$n" 2>/dev/null)" in
            ghcr.io/cmasiah/conserve-mass|ghcr.io/cmasiah/conserve-mass:*) CONTAINER=$n; break ;;
        esac
    done
fi
version=$(docker exec "${CONTAINER:-conserve-mass}" python -c \
  "from app.config import APP_VERSION; print(APP_VERSION)" 2>/dev/null || echo unknown)
printf 'result=%s\nstarted=%s\nfinished=%s\nversion=%s\n' \
  "$result" "$started" "$(date -Iseconds)" "$version" | put update-status
