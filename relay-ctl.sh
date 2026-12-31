#!/usr/bin/env bash
# Allowlisted root helper for Gaming Relay GUI (invoked via pkexec).
# Monitors stdin for "stop" or EOF so closing/crashing the GUI tears down cleanly with zero second prompt.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACTION="${1:-}"
shift || true

CHILD_PID=""
WATCH_PID=""
STOPPING=0

run_supervised() {
  if [[ "${EUID}" -ne 0 ]]; then
    echo "[relay-ctl] must be run as root (via pkexec)" >&2
    exit 1
  fi
  STOPPING=0
  cleanup() {
    set +e
    trap - EXIT TERM INT HUP
    if [[ -n "${WATCH_PID}" ]]; then
      kill "${WATCH_PID}" 2>/dev/null || true
      wait "${WATCH_PID}" 2>/dev/null || true
    fi
    if [[ -n "${CHILD_PID}" ]] && kill -0 "${CHILD_PID}" 2>/dev/null; then
      kill -TERM "${CHILD_PID}" 2>/dev/null || true
      wait "${CHILD_PID}" 2>/dev/null || true
    fi
  }
  trap cleanup EXIT
  trap 'STOPPING=1; if [[ -n "${CHILD_PID}" ]]; then kill -TERM "${CHILD_PID}" 2>/dev/null || true; fi' TERM INT HUP

  # Preserve real stdin pipe on fd 3 because non-interactive bash redirects fd 0 to /dev/null for backgrounded subshells.
  exec 3<&0
  "$@" </dev/null 3<&- &
  CHILD_PID=$!

  (
    while IFS= read -r -u 3 line; do
      [[ "${line}" == "stop" ]] && break
    done
    kill -TERM "$$" 2>/dev/null || true
  ) &
  WATCH_PID=$!
  exec 3<&-

  local rc=0
  while kill -0 "${CHILD_PID}" 2>/dev/null; do
    rc=0
    wait "${CHILD_PID}" || rc=$?
    kill -0 "${CHILD_PID}" 2>/dev/null || break
  done
  if [[ "${STOPPING}" -eq 1 ]]; then
    return 0
  fi
  return "${rc}"
}

case "${ACTION}" in
  poe)
    run_supervised "${DIR}/run-poe-ultra.sh" --apply --mp4-h3
    ;;
  deadlock-auto)
    run_supervised "${DIR}/play.sh" deadlock --site "ams par fra mad" --turn
    ;;
  deadlock-tunnel)
    run_supervised "${DIR}/play.sh" deadlock --site "ams par fra mad" --turn --turn-mode tunnel
    ;;
  deadlock-pin)
    sites=()
    for tok in "$@"; do
      if [[ ! "${tok}" =~ ^[a-z]{3,5}$ ]]; then
        echo "[relay-ctl] invalid site token: ${tok}" >&2
        exit 2
      fi
      sites+=("${tok}")
    done
    if [[ ${#sites[@]} -eq 0 ]]; then
      sites=(ams par fra mad)
    fi
    run_supervised "${DIR}/play.sh" deadlock --site "${sites[*]}" --no-turn
    ;;
  down-poe)
    [[ "${EUID}" -eq 0 ]] || { echo "[relay-ctl] must be run as root" >&2; exit 1; }
    exec "${DIR}/run-poe-ultra.sh" --down
    ;;
  down-deadlock)
    [[ "${EUID}" -eq 0 ]] || { echo "[relay-ctl] must be run as root" >&2; exit 1; }
    exec "${DIR}/play.sh" --down
    ;;
  *)
    echo "[relay-ctl] rejected unknown action: ${ACTION}" >&2
    exit 2
    ;;
esac
