#!/bin/sh
# The daemon as a container: nothing to install but Docker. macOS and Linux.
# What each flag is for: docs/container.md.
#
#   packaging/docker.sh start [version]   default: the version of this checkout
#   packaging/docker.sh stop              live sessions end with it
#   packaging/docker.sh log               follow its log
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NAME=odoo-sheller
LABEL=io.github.romi477.odoo-sheller
STATE="$HOME/.odoo-sheller"

die() { echo "$@" >&2; exit 1; }

exists() { docker inspect --format '{{.State.Status}}' "$NAME" >/dev/null 2>&1; }

# `stop` and `start` remove a container; the label proves it is one of ours.
assert_ours() {
    found="$(docker inspect --format "{{index .Config.Labels \"$LABEL\"}}" "$NAME" 2>/dev/null || true)"
    [ "$found" = daemon ] || die "a container named $NAME exists and is not this daemon. Not touching it."
}

start() {
    if exists; then
        assert_ours
        if [ "$(docker inspect --format '{{.State.Status}}' "$NAME")" = running ]; then
            echo "already running — http://127.0.0.1:8765/web"
            return
        fi
        docker rm "$NAME" >/dev/null
    fi
    version="${1:-$(sed -n 's/^version = "\(.*\)"/\1/p' "$ROOT/pyproject.toml")}"
    socket=/var/run/docker.sock
    # Rootless Docker on Linux keeps its socket here instead.
    if [ ! -S "$socket" ] && [ -S "${XDG_RUNTIME_DIR:-}/docker.sock" ]; then
        socket="$XDG_RUNTIME_DIR/docker.sock"
    fi
    # First, and as this user: Docker would create it as root.
    mkdir -p "$STATE"
    # 127.0.0.1 is the whole security boundary: the API has no authentication.
    if ! docker run -d --name "$NAME" \
        -v "$socket:/var/run/docker.sock" \
        -v "$STATE:/data/.odoo-sheller" \
        -e ODOO_SHELLER_UID="$(id -u)" -e ODOO_SHELLER_GID="$(id -g)" \
        -p 127.0.0.1:8765:8765 \
        "ghcr.io/romi477/odoo-sheller:$version" >/dev/null
    then
        # A taken port leaves the container behind, and its name with it.
        docker rm "$NAME" >/dev/null 2>&1 || true
        die "the container did not start, see above. If the pull was denied, run: docker login ghcr.io"
    fi
    i=0
    until [ "$(docker inspect --format '{{.State.Health.Status}}' "$NAME")" = healthy ]; do
        i=$((i + 1))
        if [ "$i" -gt 60 ] || [ "$(docker inspect --format '{{.State.Status}}' "$NAME")" != running ]; then
            docker logs --tail 10 "$NAME" >&2
            die "the daemon in the container is not answering"
        fi
        sleep 1
    done
    echo "started — http://127.0.0.1:8765/web"
}

case "${1:-}" in
    start) start "${2:-}" ;;
    stop)
        exists || { echo "not running"; exit 0; }
        assert_ours
        docker stop "$NAME" >/dev/null
        docker rm "$NAME" >/dev/null
        echo "stopped" ;;
    log) docker logs -f "$NAME" ;;
    *) die "usage: $0 start [version]|stop|log" ;;
esac
