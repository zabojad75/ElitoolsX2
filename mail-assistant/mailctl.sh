#!/bin/bash
# mail-assistant manual control (Rust): dashboard (:8090) + LLM gateway (:8080).
#
# Nothing here starts at boot. Run it yourself, or let llmnpu's
# start_panel.sh call `start` when you launch the panel.
#
# Python remains available as a rollback backup:
#   ./mailctl.sh stop && ./mailctl-python.sh start
#
#   ./mailctl.sh start|stop|restart|status
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="$ROOT/$(basename "${BASH_SOURCE[0]}")"
RUN="$ROOT/run"
BIN="$ROOT/rust/target/release/mail-assistant"
mkdir -p "$RUN"

SERVICES="gateway server"

port_of()   { case "$1" in gateway) echo 8080 ;; server) echo 8090 ;; esac; }

# PIDs of this project's Rust `mail-assistant <name>` process, whether started
# by this script or by hand. Matches the subcommand and either this working
# directory or this project's binary path, so other projects are untouched.
find_pids() {
    local name=$1 pid cwd cmd
    for pid in $(pgrep -f "mail-assistant ${name}" 2>/dev/null); do
        cwd=$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
        if [[ "$cmd" == *"mail-assistant ${name}"* ]] && { [ "$cwd" = "$ROOT" ] || [[ "$cmd" == *"$ROOT"* ]]; }; then
            echo "$pid"
        fi
    done
}

# Fast liveness check: is something listening on the service port? (HTTP health
# endpoints can be slow because they probe LLM backends.)
is_up() {
    local port
    port=$(port_of "$1")
    (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null
}

start_one() {
    local name=$1 port pid
    port=$(port_of "$name")
    pid=$(find_pids "$name" | head -n1)
    if [ -n "$pid" ]; then
        echo "  $name : already running (pid $pid, :$port)"
        return 0
    fi
    if [ ! -x "$BIN" ]; then
        echo "  $name : FAILED — Rust binary missing at $BIN (run: cd rust && cargo build --release; need Cargo/Rust)" >&2
        return 1
    fi
    ( cd "$ROOT" && setsid nohup "$BIN" "$name" >> "$ROOT/${name}.log" 2>&1 < /dev/null & )
    for _ in $(seq 1 40); do
        if is_up "$name"; then
            pid=$(find_pids "$name" | head -n1)
            [ -n "$pid" ] && echo "$pid" > "$RUN/$name.pid"
            echo "  $name : started (pid ${pid:-?}, :$port)"
            return 0
        fi
        sleep 0.25
    done
    echo "  $name : FAILED to answer on :$port — see $ROOT/${name}.log" >&2
    return 1
}

stop_one() {
    local name=$1 pid pids
    pids=$(find_pids "$name")
    if [ -z "$pids" ]; then
        rm -f "$RUN/$name.pid"
        echo "  $name : not running"
        return 0
    fi
    for pid in $pids; do
        kill "$pid" 2>/dev/null && echo "  $name : stopping pid $pid"
    done
    for _ in $(seq 1 20); do
        [ -z "$(find_pids "$name")" ] && break
        sleep 0.25
    done
    for pid in $(find_pids "$name"); do
        kill -9 "$pid" 2>/dev/null && echo "  $name : force-killed pid $pid"
    done
    rm -f "$RUN/$name.pid"
}

status_one() {
    local name=$1 port pid
    port=$(port_of "$name")
    pid=$(find_pids "$name" | head -n1)
    if [ -n "$pid" ] && is_up "$name"; then
        echo "  $name : up   (pid $pid, :$port)"
    elif [ -n "$pid" ]; then
        echo "  $name : hung (pid $pid alive, :$port not answering)"
    else
        echo "  $name : down"
    fi
}

cmd="${1:-status}"
case "$cmd" in
    start)
        "$ROOT/mailctl-python.sh" stop >/dev/null 2>&1 || true
        if [ ! -x "$BIN" ] && command -v cargo >/dev/null 2>&1; then
            echo "mail-assistant: Rust binary missing; building release..."
            (cd "$ROOT/rust" && cargo build --release) >> "$ROOT/build.log" 2>&1 || true
        fi
        echo "mail-assistant: starting dashboard + gateway (Rust)"
        rc=0
        for s in $SERVICES; do start_one "$s" || rc=1; done
        exit "$rc"
        ;;
    stop)
        echo "mail-assistant: stopping dashboard + gateway"
        for s in $SERVICES; do stop_one "$s"; done
        ;;
    restart)
        "$SELF" stop
        "$SELF" start
        ;;
    status)
        echo "mail-assistant status:"
        for s in $SERVICES; do status_one "$s"; done
        host=$(ip route show default 2>/dev/null | awk '{print $3}')
        for p in 8081 8083 18181; do
            if [ -n "$host" ] && curl -sf -o /dev/null --max-time 2 "http://$host:$p/v1/models"; then
                echo "  backend :$p reachable"
            else
                echo "  backend :$p DOWN"
            fi
        done
        ;;
    *)
        echo "usage: $0 {start|stop|restart|status}" >&2
        exit 2
        ;;
esac
