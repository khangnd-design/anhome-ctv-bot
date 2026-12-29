#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

if [[ -z "${DASHBOARD_ADMIN_PASSWORD:-}" ]]; then
    echo "DASHBOARD_ADMIN_PASSWORD is required in Docker." >&2
    exit 1
fi

export DISPLAY="${DISPLAY:-:99}"
children=()
app_pid=""

shutdown() {
    trap '' TERM INT
    if [[ -n "$app_pid" ]]; then
        kill -TERM "$app_pid" 2>/dev/null || true
        wait "$app_pid" 2>/dev/null || true
    fi
    for pid in "${children[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    for pid in "${children[@]}"; do wait "$pid" 2>/dev/null || true; done
}
trap 'shutdown; exit 0' TERM INT

Xvfb "$DISPLAY" -screen 0 1366x860x24 -nolisten tcp &
children+=("$!")
for attempt in {1..50}; do
    if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then break; fi
    sleep 0.1
done
xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 || { shutdown; exit 1; }
fluxbox >/dev/null 2>&1 &
children+=("$!")

if [[ "${NOVNC_ENABLED:-1}" =~ ^(1|true|True)$ ]]; then
    # RFB is reachable only from this container. The app authenticates noVNC HTTP/WS.
    x11vnc -display "$DISPLAY" -listen 127.0.0.1 -rfbport 5900 -forever -shared -nopw -noxdamage &
    children+=("$!")
    websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 &
    children+=("$!")
fi

uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-7860}" \
    --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 90 &
app_pid="$!"
status=0
wait "$app_pid" || status="$?"
app_pid=""
shutdown
exit "$status"
