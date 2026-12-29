#!/bin/sh
# The daemon in the background, from this checkout. macOS and Linux.
#
#   packaging/daemon.sh start      start it; the first time, install it too (uv sync)
#   packaging/daemon.sh stop       ask it to stop, force it only if it will not go
#   packaging/daemon.sh restart    stop, then start: live sessions do not survive this
#   packaging/daemon.sh status     running, running but not from here, or not running
#   packaging/daemon.sh log        follow its log
#   packaging/daemon.sh key        print the admin key the web UI may ask for
#   packaging/daemon.sh mcp        print the entry for an AI agent's config
#
# ODOO_SHELLER_PORT moves the port (8765).
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${ODOO_SHELLER_PORT:-8765}"
STATE="$HOME/.odoo-sheller"
PIDFILE="$STATE/daemon.pid"
LOG="$STATE/daemon.log"
BIN="$ROOT/.venv/bin/odoo-sheller"
URL="http://127.0.0.1:$PORT/web"
MCP="$STATE/bin/odoo-sheller-mcp"

die() { echo "$@" >&2; exit 1; }

# The pid we wrote, if it is still a daemon: the file outlives a reboot, and by
# then the number may belong to anybody.
ours() {
    pid="$(cat "$PIDFILE" 2>/dev/null)" && [ -n "$pid" ] || return 1
    case "$(ps -ww -p "$pid" -o command= 2>/dev/null)" in
        *odoo-sheller*) echo "$pid" ;;
        *) return 1 ;;
    esac
}

# Whether any daemon answers, ours or not: the desktop app runs one of its own.
# The venv's Python, because a fresh Linux may have no curl.
answers() {
    [ -x "$ROOT/.venv/bin/python" ] || return 1
    "$ROOT/.venv/bin/python" -c '
import sys, urllib.request as r
r.build_opener(r.ProxyHandler({})).open(sys.argv[1], timeout=1)
' "http://127.0.0.1:$PORT/health" >/dev/null 2>&1
}

# The path the desktop app gives agents too, so one entry serves both. A link that
# works is left alone: it may be the app's. The app takes it over when it starts.
link_mcp() {
    [ -e "$MCP" ] && return
    mkdir -p "$STATE/bin"
    ln -sfn "$ROOT/.venv/bin/odoo-sheller-mcp" "$MCP"
}

start() {
    if pid="$(ours)"; then echo "already running (pid $pid) — $URL"; return; fi
    if [ ! -x "$BIN" ]; then
        command -v uv >/dev/null 2>&1 \
            || die "uv not found. Install it: https://docs.astral.sh/uv/getting-started/installation/"
        (cd "$ROOT" && uv sync --frozen --no-dev)
    fi
    link_mcp
    if answers; then
        echo "a daemon already answers, not started by this script — $URL"
        return
    fi
    mkdir -p "$STATE"
    (umask 077; : >>"$LOG")
    # The console script, not `uv run`: the pid is then the daemon itself, not a
    # wrapper whose child would survive the kill and keep the port.
    nohup "$BIN" --port "$PORT" </dev/null >>"$LOG" 2>&1 &
    pid=$!
    echo "$pid" >"$PIDFILE"
    i=0
    until answers; do
        i=$((i + 1))
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PIDFILE"
            tail -n 15 "$LOG" >&2
            die "the daemon did not start; the whole log is $LOG"
        fi
        [ "$i" -lt 60 ] || die "started (pid $pid) but not answering yet; see $LOG"
        sleep 0.5
    done
    echo "started (pid $pid) — $URL"
}

stop() {
    if ! pid="$(ours)"; then
        rm -f "$PIDFILE"
        if answers; then
            echo "a daemon answers on $PORT, but this script did not start it: stop it where it was started" >&2
            return 1
        fi
        echo "not running"
        return
    fi
    # SIGTERM closes the live sessions and journals them, which takes a few
    # seconds. A kill -9 loses those records, so it comes last.
    kill "$pid"
    i=0
    while kill -0 "$pid" 2>/dev/null; do
        i=$((i + 1))
        if [ "$i" -gt 20 ]; then echo "stuck, forcing"; kill -9 "$pid"; break; fi
        sleep 0.5
    done
    rm -f "$PIDFILE"
    echo "stopped"
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    status)
        if pid="$(ours)"; then echo "running (pid $pid) — $URL"
        elif answers; then echo "running, but not started by this script — $URL"
        else echo "not running"; fi ;;
    log) tail -f "$LOG" ;;
    key) cat "$STATE/admin.key" ;;
    mcp)
        [ -e "$MCP" ] || [ -x "$BIN" ] || die "not installed yet, run: $0 start"
        link_mcp
        cat <<JSON
{
  "mcpServers": {
    "odoo-sheller": {
      "command": "$MCP",
      "args": []
    }
  }
}
JSON
        ;;
    *) die "usage: $0 start|stop|restart|status|log|key|mcp" ;;
esac
