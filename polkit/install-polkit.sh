#!/usr/bin/env bash
# Idempotent installer for the scoped 1-click Gaming Relay Polkit rule.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SRC_DIR}/.." && pwd)"
RELAY_CTL_PATH="${REPO_DIR}/relay-ctl.sh"
TARGET_USER="${SUDO_USER:-}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo ${SRC_DIR}/install-polkit.sh" >&2
  exit 1
fi
if [[ -z "${TARGET_USER}" || ! "${TARGET_USER}" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
  echo "Error: invoke via sudo from a normal user account (invalid SUDO_USER='${TARGET_USER}')." >&2
  exit 1
fi
if [[ ! -x "${RELAY_CTL_PATH}" ]]; then
  echo "Error: relay-ctl.sh not found or not executable at ${RELAY_CTL_PATH}" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

sed "s|__RELAY_CTL_PATH__|${RELAY_CTL_PATH}|g" "${SRC_DIR}/com.adlane.gamingrelay.policy" > "${TMP_DIR}/policy"
sed "s|__USER__|${TARGET_USER}|g" "${SRC_DIR}/49-gaming-relay.rules" > "${TMP_DIR}/rules"

install -m 0644 -o root -g root "${TMP_DIR}/policy" /usr/share/polkit-1/actions/com.adlane.gamingrelay.policy
install -m 0644 -o root -g root "${TMP_DIR}/rules" /etc/polkit-1/rules.d/49-gaming-relay.rules
echo "[ok] Installed scoped 1-click Polkit policy + rule for user '${TARGET_USER}' (${RELAY_CTL_PATH})."
