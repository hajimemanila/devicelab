#!/usr/bin/env bash
set -euo pipefail

LABEL="com.devicelab.server"
UID_NUM="$(id -u)"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"

if [[ ! -f "${PLIST_PATH}" ]]; then
  echo "LaunchAgent plist not found: ${PLIST_PATH}" >&2
  exit 1
fi

HOST="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments' "${PLIST_PATH}" 2>/dev/null | awk '/--host/{getline; gsub(/^[ \t]+|[ \t]+$/, ""); print; exit}')"
PORT="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments' "${PLIST_PATH}" 2>/dev/null | awk '/--port/{getline; gsub(/^[ \t]+|[ \t]+$/, ""); print; exit}')"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8801}"
HEALTH_URL="http://${HOST}:${PORT}/api/health"

if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
else
  launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
fi

for _ in $(seq 1 25); do
  if curl -fsS "${HEALTH_URL}" >/dev/null 2>&1; then
    curl -fsS "${HEALTH_URL}"
    echo ""
    exit 0
  fi
  sleep 0.3
done

echo "DeviceLab failed health check at ${HEALTH_URL}" >&2
exit 1
