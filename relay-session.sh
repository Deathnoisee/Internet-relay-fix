#!/usr/bin/env bash
# Root session supervisor: starts the relay once under a single sudo prompt,
# writes /run/gaming-relay-ready.<appid> when ready, watches the Steam game PID,
# and tears down the relay cleanly when the game exits (no second sudo prompt).
set -euo pipefail

READY_FILE=""
RELAY_PID=""
APPID=""
AUTO_STOP=""
READY_MODE=""

cleanup() {
  set +e
  trap - EXIT
  trap '' INT TERM HUP
  [[ -n "${READY_FILE}" ]] && rm -f "${READY_FILE}"
  if [[ -n "${RELAY_PID}" ]] && kill -0 "${RELAY_PID}" 2>/dev/null; then
    # Send SIGTERM first: non-interactive bash background jobs ignore SIGINT by default.
    kill -TERM "${RELAY_PID}" 2>/dev/null || true
    for _ in $(seq 25); do
      kill -0 "${RELAY_PID}" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "${RELAY_PID}" 2>/dev/null; then
      kill -KILL "${RELAY_PID}" 2>/dev/null || true
    fi
    wait "${RELAY_PID}" 2>/dev/null || true
  fi
}

is_listening() {
  python3 - "$1" <<'PY'
import sys
port_hex = f":{int(sys.argv[1]):04X}"
for path in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[3] == "0A" and parts[1].endswith(port_hex):
                    sys.exit(0)
    except OSError:
        continue
sys.exit(1)
PY
}

is_ready() {
  case "${READY_MODE}" in
    poe)  is_listening 16112 && nft list table inet poe_cf_ws >/dev/null 2>&1 ;;
    turn) [[ -e /sys/class/net/game0 ]] && ip rule show lookup 7777 2>/dev/null | grep -q . && pgrep -f 'udp-game-bridge\.py' >/dev/null 2>&1 ;;
    pin)  nft list table inet valve_relays >/dev/null 2>&1 ;;
    *)    return 1 ;;
  esac
}

game_binary_running() {
  case "${APPID}" in
    1422450) pgrep -fi "deadlock\.exe|project8\.exe" >/dev/null 2>&1 ;;
    2694490) pgrep -fi "PathOfExile" >/dev/null 2>&1 ;;
    *)       pgrep -f "SteamLaunch AppId=${APPID}" >/dev/null 2>&1 ;;
  esac
}

steam_activity_running() {
  game_binary_running || pgrep -f "SteamLaunch AppId=${APPID}|compatdata/${APPID}|shadercache/${APPID}" >/dev/null 2>&1
}

main() {
  [[ "${EUID}" -eq 0 ]] || { echo "relay-session.sh must run with sudo" >&2; exit 1; }

  APPID="${1:?missing appid}"
  AUTO_STOP="${2:?missing auto_stop (0|1)}"
  READY_MODE="${3:?missing ready_mode (poe|turn|pin)}"
  shift 3
  [[ "${1:-}" == "--" ]] && shift
  [[ $# -ge 1 ]] || { echo "missing relay command" >&2; exit 1; }

  READY_FILE="${GAMING_RELAY_READY_FILE:-/run/gaming-relay-ready.${APPID}}"
  trap cleanup EXIT
  trap 'exit 0' TERM
  trap 'exit 130' INT HUP

  rm -f "${READY_FILE}"
  "$@" &
  RELAY_PID=$!

  local ready=0
  for _ in $(seq 120); do
    if ! kill -0 "${RELAY_PID}" 2>/dev/null; then
      echo "[session] Relay exited before becoming ready." >&2
      exit 1
    fi
    if is_ready; then
      ready=1
      break
    fi
    sleep 0.25
  done

  if [[ "${ready}" -ne 1 ]]; then
    echo "[session] Timed out waiting for relay (${READY_MODE}) to become ready." >&2
    exit 1
  fi

  umask 022
  echo "ready" > "${READY_FILE}"
  echo "[session] Relay (${READY_MODE}) ready — launching Steam app ${APPID}..."

  if [[ "${AUTO_STOP}" == "1" ]]; then
    local seen=0 launch_streak=0 misses=0
    for _ in $(seq 100); do
      kill -0 "${RELAY_PID}" 2>/dev/null || exit 0
      if game_binary_running; then
        seen=1
        echo "[session] Game detected (AppId=${APPID}) — relay will auto-stop when you exit (or Ctrl+C)."
        break
      fi
      if pgrep -f "SteamLaunch AppId=${APPID}" >/dev/null 2>&1; then
        launch_streak=$((launch_streak + 1))
        if [[ "${launch_streak}" -ge 5 ]]; then
          seen=1
          echo "[session] Game detected (AppId=${APPID}) — relay will auto-stop when you exit (or Ctrl+C)."
          break
        fi
      else
        launch_streak=0
      fi
      sleep 3
    done

    if [[ "${seen}" -eq 1 ]]; then
      while kill -0 "${RELAY_PID}" 2>/dev/null; do
        sleep 3
        if steam_activity_running; then
          misses=0
        else
          misses=$((misses + 1))
          if [[ "${misses}" -ge 5 ]]; then
            echo "[session] Game closed — stopping relay and restoring direct Fibre..."
            exit 0
          fi
        fi
      done
    else
      echo "[session] Game process not detected within 300s — keeping relay active until Ctrl+C."
      wait "${RELAY_PID}" || true
    fi
  else
    wait "${RELAY_PID}" || true
  fi
}

main "$@"
