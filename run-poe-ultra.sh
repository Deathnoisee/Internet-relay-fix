#!/usr/bin/env bash
# One-command daily launcher for Exp 1 ULTRA v3.3 (Cloudflare Worker TCP-over-WSS + H3-QUIC downlink).
# Usage:
#   ./run-poe-ultra.sh                     # print-only preview
#   ./run-poe-ultra.sh --farm              # two-phase EU + Western-EU DO colo farming -> eu_hubs.json
#   sudo ./run-poe-ultra.sh --apply        # single-path ULTRA v3.3 (DSCP46 + BBR + ECMP race)
#   sudo ./run-poe-ultra.sh --apply --mp   # 2-leg Multipath DO (dual uplink, persisted quota guard)
#   sudo ./run-poe-ultra.sh --apply --mp3  # 3-leg Multipath DO (dual uplink, persisted quota guard)
#   sudo ./run-poe-ultra.sh --apply --mp4     # 4-leg TCP-WS Multipath DO (3x ALG + 1x ORN, dual up)
#   sudo ./run-poe-ultra.sh --apply --mp4-h3  # HYBRID: 4x H3-QUIC UDP:443 down + 2x TCP-WS dual up!
#   sudo ./run-poe-ultra.sh --down         # manual cleanup
#
# Pressing Ctrl+C while running automatically removes table inet poe_cf_ws and /run/poe-relay!
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_SRC="${SCRIPT_DIR}/lib/poe-ws-bridge.py"
RUN_DIR="/run/poe-relay"
STATE_DIR="/var/tmp/poe-relay"
QUOTA_FILE="${STATE_DIR}/quota.json"
IP_LOG_FILE="${STATE_DIR}/seen-ips.jsonl"
NFT_FILE="${SCRIPT_DIR}/lib/poe_cf_ws.nft"
HUBS_FILE="${SCRIPT_DIR}/lib/eu_hubs.json"
TOKEN_FILE="${SCRIPT_DIR}/.token"
WORKER_ENV_FILE="${SCRIPT_DIR}/worker.env"
resolve_worker_url() {
  python3 - "$WORKER_ENV_FILE" "$HUBS_FILE" <<'PY'
import json, pathlib, sys
env_p, hubs_p = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
if env_p.is_file():
    for raw in env_p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "WORKER_URL":
            val = v.strip().strip('"').strip("'")
            if val:
                print(val)
                raise SystemExit(0)
if hubs_p.is_file():
    try:
        u = str(json.loads(hubs_p.read_text(encoding="utf-8")).get("worker_url", "") or "").strip()
        if u:
            print(u)
            raise SystemExit(0)
    except (OSError, ValueError):
        pass
PY
}
WORKER_URL="${WORKER_URL:-$(resolve_worker_url || true)}"
LISTEN_ADDR="${LISTEN_ADDR:-127.0.0.1:16112}"
LISTEN_PORT="${LISTEN_ADDR##*:}"
BRIDGE_PID=""

HUB_ARGS=()
if [[ -f "${HUBS_FILE}" ]]; then
  HUB_ARGS=(--hubs-file "${HUBS_FILE}")
else
  HUB_ARGS=(--do weur)
fi

ACTION="print"
EXTRA_ARGS=()

parse_args() {
  while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply)  ACTION="apply"; shift ;;
    --down)   ACTION="down"; shift ;;
    --print)  ACTION="print"; shift ;;
    --farm)   ACTION="farm"; shift ;;
    --mp)     EXTRA_ARGS+=(--multipath --mp-legs 2 --uplink dual --smart-direct-ms 0 "${HUB_ARGS[@]}"); shift ;;
    --mp3)    EXTRA_ARGS+=(--multipath --mp-legs 3 --uplink dual --smart-direct-ms 0 "${HUB_ARGS[@]}"); shift ;;
    --mp4)    EXTRA_ARGS+=(--multipath --mp-legs 4 --uplink dual --smart-direct-ms 0 "${HUB_ARGS[@]}"); shift ;;
    --mp4-h3) EXTRA_ARGS+=(--multipath --mp-legs 2 --uplink dual --h3-down --h3-legs 4 --smart-direct-ms 0 "${HUB_ARGS[@]}"); shift ;;
    -h|--help)
      echo "Usage:"
      echo "  $0                                   # print-only preview"
      echo "  $0 --farm                            # farm pinned EU + Western-EU DO hubs (no root required)"
      echo "  sudo $0 --apply [flags...]           # single-path ULTRA v3.3 (auto-cleans on Ctrl+C)"
      echo "  sudo $0 --apply --mp [flags...]      # 2-leg Multipath DO (dual uplink)"
      echo "  sudo $0 --apply --mp3 [flags...]     # 3-leg Multipath DO (dual uplink)"
      echo "  sudo $0 --apply --mp4 [flags...]     # 4-leg TCP-WS Multipath DO (dual uplink)"
      echo "  sudo $0 --apply --mp4-h3 [flags...]  # HYBRID 4x H3-QUIC UDP:443 down + 2x TCP-WS dual up"
      echo "  sudo $0 --down                       # manual cleanup of nftables + /run/poe-relay"
      exit 0
      ;;
    *) EXTRA_ARGS+=("$1"); shift ;;
  esac
done
}

is_listening() {
  local port="${1:-${LISTEN_PORT}}"
  python3 - "${port}" <<'PY'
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

cleanup() {
  set +e
  trap - EXIT
  trap '' INT TERM HUP
  echo ""
  echo "[cleanup] Removing nftables table inet poe_cf_ws, stopping bridge, and cleaning ${RUN_DIR}..."
  # Tear down nftables redirect FIRST so traffic immediately returns to direct Fibre even if bridge is slow to exit
  nft delete table inet poe_cf_ws 2>/dev/null || true
  if [[ -n "${BRIDGE_PID}" ]] && kill -0 "${BRIDGE_PID}" 2>/dev/null; then
    kill -TERM "${BRIDGE_PID}" 2>/dev/null || true
    for _ in $(seq 10); do
      kill -0 "${BRIDGE_PID}" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "${BRIDGE_PID}" 2>/dev/null; then
      kill -KILL "${BRIDGE_PID}" 2>/dev/null || true
    fi
    wait "${BRIDGE_PID}" 2>/dev/null || true
  fi
  if [[ "${ACTION}" == "down" ]]; then
    pkill -TERM -f '/run/poe-relay/(bridge\.py|poe-h3-quic)' 2>/dev/null || true
    sleep 0.3
    pkill -KILL -f '/run/poe-relay/(bridge\.py|poe-h3-quic)' 2>/dev/null || true
  fi
  rm -rf "${RUN_DIR}"
  rm -f /tmp/poe-ws-bridge.py /tmp/poe-eu-hubs.json
  echo "[cleanup] Done — system back to clean direct Fibre."
}

main() {
if [[ "${ACTION}" == "farm" ]]; then
  exec python3 "${SCRIPT_DIR}/worker/farm-eu-hubs.py" --worker-url "${WORKER_URL}" --out "${HUBS_FILE}"
fi

if [[ "${ACTION}" == "print" ]]; then
  echo "=== Exp 1 ULTRA v3.4 Daily Launcher (PRINT-ONLY) ==="
  echo "Worker : ${WORKER_URL}"
  echo "Rules  : ${NFT_FILE}"
  echo "Hubs   : ${HUBS_FILE} ($( [[ -f "${HUBS_FILE}" ]] && echo 'found' || echo 'missing — run --farm' ))"
  echo "Stage  : ${BRIDGE_SRC} -> ${RUN_DIR}/bridge.py (setpriv UID nobody, token via --token-file)"
  echo "Quota  : ${QUOTA_FILE} (persisted across restarts, UTC midnight reset)"
  echo "IP log : ${IP_LOG_FILE} (persisted JSONL of seen game server IPs/hubs/leg2_ms)"
  echo ""
  echo "Two-phase EU + Western-EU hub farming (no root needed):"
  echo "  ${SCRIPT_DIR}/run-poe-ultra.sh --farm"
  echo ""
  echo "Modes (all auto-clean nftables on Ctrl+C):"
  echo "  HYBRID 4x H3-QUIC UDP:443 Downlink + 2x TCP-WS Dual Uplink (recommended):"
  echo "    sudo ${SCRIPT_DIR}/run-poe-ultra.sh --apply --mp4-h3"
  echo "  4-leg TCP-WS Multipath DO (3x ALG + 1x ORN, dual up / 4x free down):"
  echo "    sudo ${SCRIPT_DIR}/run-poe-ultra.sh --apply --mp4"
  echo "  3-leg Multipath DO (dual up):"
  echo "    sudo ${SCRIPT_DIR}/run-poe-ultra.sh --apply --mp3"
  echo "  2-leg Multipath DO (dual up):"
  echo "    sudo ${SCRIPT_DIR}/run-poe-ultra.sh --apply --mp"
  echo "  Single-path ULTRA v3.3 (DSCP46 + BBR + ECMP race):"
  echo "    sudo ${SCRIPT_DIR}/run-poe-ultra.sh --apply"
  echo ""
  echo "Note: --mp/--mp3/--mp4/--mp4-h3 tunnel ALL game instances including Google Cloud (--smart-direct-ms 0)."
  echo "      Uplink modes: --uplink dual (default) | all | hedged (auto-steps down at 70%/90% daily quota)"
  echo ""
  echo "Optional extra flags:"
  echo "  --uplink all   --uplink hedged   --smart-direct-ms 25   --no-rebind"
  echo ""
  echo "To force cleanup anytime:"
  echo "  sudo ${SCRIPT_DIR}/run-poe-ultra.sh --down"
  exit 0
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: --${ACTION} requires root (run with sudo)." >&2
  exit 1
fi

if [[ "${ACTION}" == "down" ]]; then
  cleanup
  exit 0
fi

if [[ ! -s "${TOKEN_FILE}" ]]; then
  echo "Error: token file missing or empty at ${TOKEN_FILE}" >&2
  exit 1
fi
if [[ -z "${WORKER_URL}" ]]; then
  echo "Error: WORKER_URL is not set. Copy worker.env.example to worker.env and set your Cloudflare Worker URL." >&2
  exit 1
fi

# Guard BEFORE arming EXIT trap so a 2nd launch NEVER deletes the 1st instance's nftables or /run/poe-relay!
if is_listening "${LISTEN_PORT}"; then
  echo "Error: a relay is already listening on port ${LISTEN_PORT}. Stop the existing instance first." >&2
  exit 1
fi

# Guard against CachyOS kernel upgrades that remove /lib/modules/$(uname -r) before reboot
if [[ ! -d "/lib/modules/$(uname -r)" ]] && ! grep -q '^nft_redir ' /proc/modules; then
  echo "Error: kernel was updated while running $(uname -r) (/lib/modules/$(uname -r) missing, nft_redir not loaded)." >&2
  echo "Reboot once into the new kernel (and optionally add 'nft_redir' and 'tun' to /etc/modules-load.d/gaming-relay.conf so future CachyOS kernel updates never break it)." >&2
  exit 1
fi

  trap cleanup EXIT
  trap 'exit 0' TERM
  trap 'exit 130' INT HUP

# Stage into root-owned /run/poe-relay (outside user home 0700) so UID nobody reads token safely without ps/env exposure
install -d -m 0755 "${RUN_DIR}"
install -m 0755 "${BRIDGE_SRC}" "${RUN_DIR}/bridge.py"
install -m 0400 -o nobody "${TOKEN_FILE}" "${RUN_DIR}/token"
H3_ARGS=()
if [[ -x "${SCRIPT_DIR}/lib/poe-h3-quic" ]]; then
  install -m 0755 "${SCRIPT_DIR}/lib/poe-h3-quic" "${RUN_DIR}/poe-h3-quic"
  install -d -m 0700 -o nobody "${RUN_DIR}/h3"
  H3_ARGS=(--h3-bin "${RUN_DIR}/poe-h3-quic" --h3-sock "${RUN_DIR}/h3/h3.sock")
fi
if [[ -f "${HUBS_FILE}" ]]; then
  install -m 0644 "${HUBS_FILE}" "${RUN_DIR}/eu_hubs.json"
  for i in "${!EXTRA_ARGS[@]}"; do
    if [[ "${EXTRA_ARGS[$i]}" == "${HUBS_FILE}" ]]; then
      EXTRA_ARGS[$i]="${RUN_DIR}/eu_hubs.json"
    fi
  done
fi
# Store persistent state inside non-sticky nobody-owned dir (avoids fs.protected_regular=1 EACCES in /var/tmp)
install -d -m 0755 -o nobody -g nobody "${STATE_DIR}"
if [[ -f /var/tmp/poe-relay-quota.json && ! -e "${QUOTA_FILE}" ]]; then
  mv -n /var/tmp/poe-relay-quota.json "${QUOTA_FILE}" 2>/dev/null || true
  rm -f /var/tmp/poe-relay-quota.json.lock 2>/dev/null || true
fi
if [[ -f /var/tmp/poe-seen-ips.jsonl && ! -e "${IP_LOG_FILE}" ]]; then
  mv -n /var/tmp/poe-seen-ips.jsonl "${IP_LOG_FILE}" 2>/dev/null || true
fi
[[ -e "${QUOTA_FILE}" ]] || install -m 0644 -o nobody -g nobody /dev/null "${QUOTA_FILE}"
[[ -e "${IP_LOG_FILE}" ]] || install -m 0644 -o nobody -g nobody /dev/null "${IP_LOG_FILE}"
chown nobody:nobody "${QUOTA_FILE}" "${IP_LOG_FILE}"
chmod 0644 "${QUOTA_FILE}"
chmod 0644 "${IP_LOG_FILE}"
sysctl -qw net.ipv4.tcp_slow_start_after_idle=0 || true

echo "[ok] Starting Exp 1 ULTRA v3.4 (--auto-edge --cc bbr --race 4 ${EXTRA_ARGS[*]})..."
(
  cd "${RUN_DIR}"
  exec setpriv --reuid=65534 --regid=65534 --clear-groups \
    python3 "${RUN_DIR}/bridge.py" --transparent \
    --listen "${LISTEN_ADDR}" \
    --auto-edge --cc bbr --race 4 \
    --worker-url "${WORKER_URL}" \
    --token-file "${RUN_DIR}/token" \
    --quota-file "${QUOTA_FILE}" \
    --quota-game poe2 \
    --ip-log "${IP_LOG_FILE}" \
    "${H3_ARGS[@]}" \
    "${EXTRA_ARGS[@]}"
) &
BRIDGE_PID=$!

# Wait for :16112 to bind BEFORE applying nftables redirect so PoE never hits a closed port
BOUND=0
for _ in $(seq 50); do
  if ! kill -0 "${BRIDGE_PID}" 2>/dev/null; then
    echo "Error: bridge exited before binding ${LISTEN_ADDR}." >&2
    exit 1
  fi
  if is_listening "${LISTEN_PORT}"; then
    BOUND=1
    break
  fi
  sleep 0.2
done
if [[ "${BOUND}" -ne 1 ]]; then
  echo "Error: bridge did not bind ${LISTEN_ADDR} within 10s." >&2
  exit 1
fi

nft delete table inet poe_cf_ws 2>/dev/null || true
nft -f "${NFT_FILE}"
echo "[ok] Bound ${LISTEN_ADDR} and loaded nftables redirect (${NFT_FILE}) — Ctrl+C will auto-clean everything."
echo ""

  wait "${BRIDGE_PID}"
}

parse_args "$@"
main
