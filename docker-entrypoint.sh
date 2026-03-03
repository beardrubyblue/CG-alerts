#!/usr/bin/env bash
set -euo pipefail

ENABLE_VNC="${ENABLE_VNC:-true}"

if [[ "${ENABLE_VNC,,}" == "true" || "${ENABLE_VNC}" == "1" ]]; then
  export DISPLAY="${DISPLAY:-:99}"
  VNC_RESOLUTION="${VNC_RESOLUTION:-1366x768x24}"
  NOVNC_PORT="${NOVNC_PORT:-6080}"
  VNC_PORT="${VNC_PORT:-5900}"
  DISPLAY_NUM="${DISPLAY#:}"
  DISPLAY_NUM="${DISPLAY_NUM%%.*}"

  # Clean stale lock/socket from previous crashed run.
  rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}"

  Xvfb "${DISPLAY}" -screen 0 "${VNC_RESOLUTION}" -ac +extension RANDR > /tmp/xvfb.log 2>&1 &
  XVFB_PID=$!

  for _ in $(seq 1 50); do
    if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
      echo "Xvfb failed to start. Log:"
      cat /tmp/xvfb.log || true
      exit 1
    fi
    if [[ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]]; then
      break
    fi
    sleep 0.2
  done

  if [[ ! -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]]; then
    echo "Xvfb socket was not created for DISPLAY=${DISPLAY}. Log:"
    cat /tmp/xvfb.log || true
    exit 1
  fi

  x11vnc \
    -display "${DISPLAY}" \
    -rfbport "${VNC_PORT}" \
    -forever \
    -shared \
    -nopw \
    -xkb > /tmp/x11vnc.log 2>&1 &

  websockify --web=/usr/share/novnc "${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" > /tmp/novnc.log 2>&1 &

  echo "noVNC is available on port ${NOVNC_PORT} (open /vnc.html)."
fi

exec "$@"
