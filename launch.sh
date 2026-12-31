#!/usr/bin/env bash
# Smart launcher for Path of Exile 2 & Deadlock:
#   - Always runs a spike/jitter/p95/loss-aware probe (stricter thresholds during 19:00–23:45)
#   - Saves full per-session logs to Gaming-Relay/logs/<game>-YYYY-MM-DD_HH-MM-SS.log (+ latest-<game>.log)
#   - Reliably launches Steam (waits for IPC if Steam is running; detaches cleanly if not)
#   - Auto-stops & cleans up relay when the game exits (single sudo prompt)
set -euo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
GAME="${1:?usage: launch.sh <poe2|deadlock> [--check] [--force-relay] [--direct] [--down] [--threshold N] [--ignore-time|--peak] [--no-auto-stop]}"
shift

case "${GAME}" in
  poe2)     APPID="2694490"; LABEL="Path of Exile 2" ;;
  deadlock) APPID="1422450"; LABEL="Deadlock" ;;
  *)        echo "Unknown game: ${GAME} (expected poe2 or deadlock)" >&2; exit 2 ;;
esac

STEAM_BIN="${STEAM_BIN:-/usr/bin/steam}"
CHECK_ONLY=0
FORCE_RELAY=0
FORCE_DIRECT=0
DO_DOWN=0
AUTO_STOP=1
IGNORE_TIME=0
THRESH=120

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check)               CHECK_ONLY=1 ;;
    --force-relay)         FORCE_RELAY=1 ;;
    --direct)              FORCE_DIRECT=1 ;;
    --down)                DO_DOWN=1 ;;
    --no-auto-stop)        AUTO_STOP=0 ;;
    --ignore-time|--peak)  IGNORE_TIME=1 ;;
    --threshold)           THRESH="${2:?missing threshold ms}"; shift ;;
    -h|--help)
      echo "Usage: ${GAME} [--check] [--force-relay] [--direct] [--down] [--threshold MS] [--peak] [--no-auto-stop]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
  shift
done

if [[ "${DO_DOWN}" -eq 1 ]]; then
  sudo "${DIR}/run-poe-ultra.sh" --down || true
  sudo "${DIR}/play.sh" --down || true
  exit 0
fi

LOG_DIR="${DIR}/logs"
LOG_FILE=""
if [[ "${CHECK_ONLY}" -eq 0 ]]; then
  mkdir -p "${LOG_DIR}"
  LOG_FILE="${LOG_DIR}/${GAME}-$(date +%Y-%m-%d_%H-%M-%S).log"
  ln -sfn "${LOG_FILE}" "${LOG_DIR}/latest-${GAME}.log"
  ls -1t "${LOG_DIR}/${GAME}-"*.log 2>/dev/null | tail -n +26 | xargs -r rm -f || true
  printf '=== %s session started %s ===\n' "${LABEL}" "$(date -Is)" > "${LOG_FILE}"
fi

log_line() {
  echo "$*"
  if [[ -n "${LOG_FILE}" ]]; then
    echo "$*" >> "${LOG_FILE}"
  fi
}

# Disconnect Cloudflare WARP automatically before checking/playing (avoids +315ms detour)
if [[ "${CHECK_ONLY}" -eq 0 && "${FORCE_DIRECT}" -eq 0 && -e /sys/class/net/CloudflareWARP ]]; then
  if command -v warp-cli >/dev/null 2>&1; then
    log_line "[launch] Disconnecting Cloudflare WARP first so it doesn't add +315ms..."
    warp-cli disconnect >/dev/null 2>&1 || true
    sleep 1
  fi
fi

DECISION="DIRECT"
CLEAN_SITES=""

if [[ "${FORCE_DIRECT}" -eq 1 ]]; then
  DECISION="DIRECT"
  log_line "[launch] Forced DIRECT mode."
elif [[ "${FORCE_RELAY}" -eq 1 ]]; then
  if [[ "${GAME}" == "poe2" ]]; then
    DECISION="RELAY"
  else
    DECISION="TURN"
  fi
  log_line "[launch] Forced ${DECISION} mode."
else
  CHECK_ARGS=("${GAME}" --threshold "${THRESH}")
  [[ "${IGNORE_TIME}" -eq 1 ]] && CHECK_ARGS+=(--ignore-time)
  OUT=""
  RC=0
  OUT="$(python3 "${DIR}/check-ping.py" "${CHECK_ARGS[@]}")" || RC=$?
  echo "${OUT}"
  if [[ -n "${LOG_FILE}" ]]; then
    printf '%s\n' "${OUT}" >> "${LOG_FILE}"
  fi
  if [[ "${RC}" -eq 0 ]]; then
    DECISION="DIRECT"
  elif [[ "${RC}" -eq 11 ]]; then
    DECISION="PIN"
    CLEAN_SITES="$(echo "${OUT}" | awk -F= '/^CLEAN_SITES=/{print $2; exit}')"
  elif [[ "${RC}" -eq 10 ]]; then
    if [[ "${GAME}" == "poe2" ]]; then
      DECISION="RELAY"
    else
      DECISION="TURN"
    fi
  else
    log_line "[launch] Ping check exited with unexpected code ${RC}; defaulting to DIRECT."
    DECISION="DIRECT"
  fi
fi

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  echo "[check] Result for ${LABEL}: ${DECISION}${CLEAN_SITES:+ (${CLEAN_SITES})}"
  exit 0
fi

log_line "[launch] Decision: ${DECISION}${CLEAN_SITES:+ (${CLEAN_SITES})}"
log_line "[launch] Log file: ${LOG_FILE} (symlink: ${LOG_DIR}/latest-${GAME}.log)"

launch_steam_game() {
  local uri="steam://rungameid/${APPID}"
  if pgrep -u "$(id -u)" -x steam >/dev/null 2>&1; then
    # Steam is already running: send IPC synchronously so kitty/script cannot exit before steam.pipe receives it!
    log_line "[launch] Sending launch request to running Steam (${uri})..."
    local s_out="" s_rc=0
    s_out="$(timeout 12 "${STEAM_BIN}" "${uri}" </dev/null 2>&1)" || s_rc=$?
    if [[ -n "${s_out}" ]]; then
      log_line "[steam] ${s_out}"
    fi
    sleep 1
    if [[ "${s_rc}" -eq 0 || "${s_rc}" -eq 124 ]]; then
      log_line "[launch] Launch request sent to Steam (AppId=${APPID})."
    else
      log_line "[launch] WARN: steam returned exit code ${s_rc} while launching ${uri}."
    fi
  else
    # Steam is not running yet: detach cleanly from kitty's cgroup/session so closing the terminal cannot kill Steam.
    log_line "[launch] Starting Steam detached (${uri})..."
    if command -v systemd-run >/dev/null 2>&1; then
      systemd-run --user --quiet --collect "${STEAM_BIN}" "${uri}" </dev/null >>"${LOG_FILE}" 2>&1 || \
        setsid -f "${STEAM_BIN}" "${uri}" </dev/null >>"${LOG_FILE}" 2>&1
    else
      setsid -f "${STEAM_BIN}" "${uri}" </dev/null >>"${LOG_FILE}" 2>&1
    fi
    sleep 2
    log_line "[launch] Steam startup triggered (AppId=${APPID})."
  fi
}

if [[ "${DECISION}" == "DIRECT" ]]; then
  launch_steam_game
  exit 0
fi

# Determine relay command & readiness check
READY_MODE=""
RELAY_CMD=()
if [[ "${DECISION}" == "RELAY" ]]; then
  READY_MODE="poe"
  RELAY_CMD=("${DIR}/run-poe-ultra.sh" --apply --mp4-h3)
elif [[ "${DECISION}" == "TURN" ]]; then
  READY_MODE="turn"
  RELAY_CMD=("${DIR}/play.sh" deadlock --site "ams par fra mad" --turn)
elif [[ "${DECISION}" == "PIN" ]]; then
  READY_MODE="pin"
  RELAY_CMD=("${DIR}/play.sh" deadlock --site "${CLEAN_SITES}")
fi

log_line "[launch] Starting ${LABEL} with ${DECISION}${CLEAN_SITES:+ (${CLEAN_SITES})}..."
log_line "[launch] Steam will launch automatically once the relay is ready (single sudo prompt)."

# Validate sudo interactively BEFORE piping relay output through tee
sudo -v

# Background watcher running as the invoking user (preserves Wayland/DBus for Steam)
READY_FILE="/run/gaming-relay-ready.${APPID}.$$"
(
  for _ in $(seq 160); do
    if [[ -f "${READY_FILE}" ]]; then
      launch_steam_game
      exit 0
    fi
    sleep 0.25
  done
  log_line "[launch] Timed out waiting for ${READY_FILE}; launch ${LABEL} manually from Steam if relay is up."
) &
STEAM_WAITER=$!
trap 'kill "${STEAM_WAITER}" 2>/dev/null || true' EXIT

set +e
sudo env "GAMING_RELAY_READY_FILE=${READY_FILE}" "${DIR}/relay-session.sh" "${APPID}" "${AUTO_STOP}" "${READY_MODE}" -- "${RELAY_CMD[@]}" 2>&1 | tee -i -a "${LOG_FILE}"
RC="${PIPESTATUS[0]}"
set -e
if [[ "${RC}" -ne 0 && "${RC}" -ne 130 && -t 0 ]]; then
  read -r -n 1 -p "[launch] Relay exited with error (code ${RC}). Press any key to close..." || true
  echo ""
fi
exit "${RC}"
