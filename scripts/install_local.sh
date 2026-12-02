#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_DIR="${CONTEXT_HANDOFF_INSTALL_DIR:-${HOME}/.gemini/config/plugins/context-handoff}"
TARGET_PARENT="$(dirname "${TARGET_DIR}")"
mkdir -p "${TARGET_PARENT}"

STAGING_DIR="$(mktemp -d "${TARGET_PARENT}/.context-handoff-install.XXXXXX")"
cleanup() {
  rm -rf "${STAGING_DIR}"
}
trap cleanup EXIT

mkdir -p "${STAGING_DIR}"
cp "${REPO_ROOT}/plugin.json" "${STAGING_DIR}/plugin.json"
cp "${REPO_ROOT}/hooks.json" "${STAGING_DIR}/hooks.json"
cp "${REPO_ROOT}/README.md" "${STAGING_DIR}/README.md"
cp "${REPO_ROOT}/LICENSE" "${STAGING_DIR}/LICENSE"
cp -R "${REPO_ROOT}/assets" "${STAGING_DIR}/assets"
cp -R "${REPO_ROOT}/hooks" "${STAGING_DIR}/hooks"
cp -R "${REPO_ROOT}/skills" "${STAGING_DIR}/skills"

find "${STAGING_DIR}" -type d -name "__pycache__" -prune -exec rm -rf {} +
find "${STAGING_DIR}" -type f -name "*.pyc" -delete

chmod 755 "${STAGING_DIR}"
chmod +x "${STAGING_DIR}/hooks/context_health.py"
chmod +x "${STAGING_DIR}/skills/context-handoff/scripts/"*.py

if [ -L "${TARGET_DIR}" ]; then
  rm -f "${TARGET_DIR}"
fi
rm -rf "${TARGET_DIR}"
mv "${STAGING_DIR}" "${TARGET_DIR}"

echo "Installed context-handoff plugin to ${TARGET_DIR}"
