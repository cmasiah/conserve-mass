#!/bin/bash
# Pull the newest published image and restart. Config, .env and database are untouched.
# If the new version doesn't come up healthy within 3 minutes, roll back automatically.
# Usage (Unraid terminal):  bash /mnt/user/appdata/conserve-mass-src/update.sh
# Roll back to one build:   bash .../update.sh sha-<full commit id>   (or a version: 0.5.0)
#   That pins the image only for this run; the next plain update returns to the channel
#   set in .env.
set -euo pipefail

cd "$(dirname "$0")"
# The container may have been renamed (Docker tab: Edit > Name): find the one made from our image.
# Asked of each container itself: `docker ps` shows a bare image id once a newer image has been
# pulled, so its Image column can't be trusted. Set CMASS_CONTAINER to pick one by name.
find_container() {   # $1 = "-a" for stopped ones too
    for n in $(docker ps $1 --format '{{.Names}}' 2>/dev/null); do
        case "$(docker inspect --format '{{.Config.Image}}' "$n" 2>/dev/null)" in
            ghcr.io/cmasiah/conserve-mass|ghcr.io/cmasiah/conserve-mass:*) echo "$n" ;;
        esac
    done
}
CONTAINER=${CMASS_CONTAINER:-}
if [ -z "$CONTAINER" ]; then
    found=$(find_container)                                  # the running one, if there is exactly one
    [ "$(printf '%s\n' "$found" | grep -c .)" = 1 ] || found=$(find_container -a)
    if [ "$(printf '%s\n' "$found" | grep -c .)" = 1 ]; then CONTAINER=$found; else CONTAINER=conserve-mass; fi
fi

# Two ways to run it on Unraid: Docker Compose (this folder), or a Docker-tab container (edited
# with its Edit button, updated by Unraid's own updater). A Docker-tab container has no compose
# label; its channel is the tag of the image it was made from.
UPDATE_CONTAINER=/usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container
MODE=compose
if docker inspect "$CONTAINER" >/dev/null 2>&1 \
   && [ -z "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$CONTAINER" 2>/dev/null)" ] \
   && { [ -x "$UPDATE_CONTAINER" ] || ls /boot/config/plugins/dockerMan/templates-user/my-*.xml >/dev/null 2>&1; }; then
    MODE=template
fi

if [ "$MODE" = template ]; then
    # Channel from the container: ghcr.io/cmasiah/conserve-mass:beta -> beta
    TAG=$(docker inspect --format '{{.Config.Image}}' "$CONTAINER" | awk -F: 'NF>1{print $NF}' | tr -d ' \r')
else
    # Channel from the local .env: CMASS_IMAGE_TAG=latest (stable, main) or beta (beta branch).
    TAG=$(grep -E '^[[:space:]]*CMASS_IMAGE_TAG=' .env 2>/dev/null | tail -1 | cut -d= -f2- \
          | tr -d "\"' \r" || true)
fi
TAG=${TAG:-latest}
if [ "$MODE" = compose ] && [ -z "${CMASS_CONTAINER:-}" ]; then
    other=$(find_container -a | grep -vx "$CONTAINER" || true)
    if [ -n "$other" ]; then
        echo "!! Found a container using this image under another name: $(echo $other)."
        echo "   Running compose would start a second copy. Set CMASS_CONTAINER=<name> and run again,"
        echo "   or update it from the Docker tab."
        exit 2
    fi
fi
echo "==> Running as: $MODE ($CONTAINER)"
echo "==> Channel: $TAG"
PIN=${1:-}
if [ -n "$PIN" ] && [ "$MODE" = template ]; then
    echo "!! A Docker-tab container switches builds from its Edit page: set Repository to"
    echo "   ghcr.io/cmasiah/conserve-mass:$PIN and press Apply."
    exit 2
fi
if [ -n "$PIN" ]; then
    if ! [[ "$PIN" =~ ^(sha-[0-9a-f]{40}|[0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
        echo "!! Not an image tag this script will switch to: $PIN"; exit 2
    fi
    echo "==> Switching to the exact build $PIN (until the next normal update)"
    TAG=$PIN
    export CMASS_IMAGE_TAG=$PIN   # overrides .env for this run's docker compose calls
fi
IMAGE=ghcr.io/cmasiah/conserve-mass:$TAG

# Keep this folder's compose file / scripts in step with the image (no git needed). They come
# from the exact commit the pulled image was built from, never from whatever is newest on a
# branch: these scripts run as root, so they only change together with a published build.
sync_scripts() {
    [ -z "$PIN" ] || return 0                 # switching to an older build: keep today's scripts
    local sha raw pair remote dest
    sha=$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$IMAGE" 2>/dev/null \
          | sed -n 's/^APP_GIT_SHA=//p' | head -1)
    if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
        echo "==> Scripts left as they are (this image doesn't name its commit)."; return 0
    fi
    raw=https://raw.githubusercontent.com/cmasiah/conserve-mass/$sha
    for pair in docker-compose.yml:docker-compose.yml update.sh:update.sh \
                unraid/update-watcher.sh:update-watcher.sh \
                deploy.env.example:deploy.env.example \
                docker-compose.override.example.yml:docker-compose.override.example.yml; do
        remote=${pair%%:*}; dest=${pair##*:}
        if curl -fsSL "$raw/$remote" -o "$dest.new" && [ -s "$dest.new" ] \
           && { case "$dest" in *.sh) bash -n "$dest.new" ;; esac; }; then
            mv "$dest.new" "$dest"
        else
            rm -f "$dest.new"
        fi
    done
}

# Local, never-committed settings (see deploy.env.example / docker-compose.override.example.yml)
[ "$MODE" = template ] || [ -f .env ] || echo "!! No local .env in $(pwd): using defaults (port 8000, TZ UTC). See deploy.env.example."
[ "$MODE" = template ] || [ -f docker-compose.override.yml ] || echo "!! No docker-compose.override.yml: not joined to a proxy network. See docker-compose.override.example.yml."

old_id=$(docker inspect --format '{{.Image}}' "$CONTAINER" 2>/dev/null || true)

echo "==> Pulling $IMAGE"
if [ "$MODE" = template ]; then docker pull "$IMAGE"; else docker compose pull; fi
new_id=$(docker image inspect --format '{{.Id}}' "$IMAGE")
sync_scripts

if [ -n "$old_id" ] && [ "$old_id" = "$new_id" ] \
   && docker exec "$CONTAINER" curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then
    echo "==> Already running the newest image."
    exit 0
fi

echo "==> Restarting"
if [ "$MODE" = template ]; then
    # Unraid's own updater: recreates the container from its template, as the Docker tab does.
    if [ ! -x "$UPDATE_CONTAINER" ]; then
        echo "!! Unraid's container updater wasn't found: update it from the Docker tab instead."; exit 1
    fi
    "$UPDATE_CONTAINER" "$CONTAINER"
else
    docker compose up -d
fi

echo "==> Waiting for the app to report healthy (up to 3 minutes)"
healthy=0
for _ in $(seq 1 36); do
    if docker exec "$CONTAINER" curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then
        healthy=1; break
    fi
    sleep 5
done

if [ "$healthy" = 1 ]; then
    # only this app's old images, not every dangling image on the server
    docker image prune -f --filter "label=org.opencontainers.image.source=https://github.com/cmasiah/conserve-mass" >/dev/null
    echo "==> Running version:"
    docker exec "$CONTAINER" sh -c 'python -c "from app.config import APP_VERSION; print(APP_VERSION)"; echo "channel=$APP_CHANNEL commit=$APP_GIT_SHA"'
    echo "==> Done. Logs: Logs tab in the app, or docker logs -f $CONTAINER"
    exit 0
fi

echo "!! The new version did not start. Last log lines:"
docker logs --tail 40 "$CONTAINER" 2>&1 || true
if [ "$MODE" = template ]; then
    echo "!! Not rolled back by itself in Docker-tab mode. To go back: Edit the container, set Repository"
    echo "   to the previous build's tag (sha-<commit> or a version) and press Apply."
    exit 1
fi
if [ -n "$old_id" ] && [ "$old_id" != "$new_id" ]; then
    echo "==> Rolling back to the previous image"
    docker tag "$old_id" "$IMAGE"
    docker compose up -d
    echo "==> Rolled back. The broken version stays skipped until a fixed one is published."
fi
exit 1
