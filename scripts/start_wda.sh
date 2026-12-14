#!/usr/bin/env bash
set -euo pipefail

FOREGROUND=0
if [[ "${1:-}" == "--foreground" ]]; then
  FOREGROUND=1
fi

PID_FILE="/tmp/devicelab-wda.pids"
LOG_FILE="/tmp/devicelab-wda.log"
WDA_PROJECT="${HOME}/WebDriverAgent/WebDriverAgent.xcodeproj"
PYMOBILE="${HOME}/devicelab/.venv/bin/pymobiledevice3"
IDEVICE_ID="/opt/homebrew/bin/idevice_id"
LSOF_BIN="/usr/sbin/lsof"

if [[ "${FOREGROUND}" -eq 0 ]]; then
  if curl -fsS --max-time 2 http://127.0.0.1:8100/status 2>/dev/null | grep -q '"ready"[[:space:]]*:[[:space:]]*true' \
    && "${LSOF_BIN}" -i :9100 -sTCP:LISTEN >/dev/null 2>&1; then
    echo "WDA already running on 8100/9100"
    exit 0
  fi
fi

if [[ -f "${PID_FILE}" ]]; then
  while IFS= read -r pid; do
    if [[ -n "${pid}" ]]; then
      kill "${pid}" 2>/dev/null || true
    fi
  done < "${PID_FILE}"
  rm -f "${PID_FILE}"
fi

pkill -f "[p]ymobiledevice3 usbmux forward 8100 8100" 2>/dev/null || true
pkill -f "[p]ymobiledevice3 usbmux forward 9100 9100" 2>/dev/null || true
pkill -f "[x]codebuild.*WebDriverAgentRunner" 2>/dev/null || true

if [[ ! -d "${WDA_PROJECT}" ]]; then
  echo "WebDriverAgent project not found: ${WDA_PROJECT}" >&2
  exit 1
fi

TEAM_ID="$(
  /usr/bin/security find-certificate -c "Apple Development" -p "${HOME}/Library/Keychains/login.keychain-db" \
    | /usr/bin/openssl x509 -noout -subject \
    | sed -n 's/.*OU=\([0-9A-Z]\{10\}\).*/\1/p'
)"
UDID="$("${IDEVICE_ID}" -l | head -n 1 || true)"

if [[ -z "${TEAM_ID}" ]]; then
  echo "Failed to extract Apple Development Team ID from keychain" >&2
  exit 1
fi
if [[ -z "${UDID}" ]]; then
  if [[ "${FOREGROUND}" -eq 1 ]]; then
    echo "No connected iOS device found via idevice_id; exiting for launchd retry"
    exit 0
  fi
  echo "No connected iOS device found via idevice_id" >&2
  exit 1
fi

TEAM_SUFFIX="${TEAM_ID: -4}"
MASKED_UDID="...${UDID: -4}"

: > "${LOG_FILE}"

XCODE_PID=""
FWD_8100_PID=""
FWD_9100_PID=""

cleanup() {
  for p in "${FWD_9100_PID}" "${FWD_8100_PID}" "${XCODE_PID}"; do
    if [[ -n "${p}" ]]; then
      kill "${p}" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  rm -f "${PID_FILE}"
}

if [[ "${FOREGROUND}" -eq 1 ]]; then
  trap 'cleanup; exit 0' TERM INT
  trap 'cleanup' EXIT

  /usr/bin/xcodebuild \
    -project "${WDA_PROJECT}" \
    -scheme WebDriverAgentRunner \
    -destination "id=${UDID}" \
    -allowProvisioningUpdates \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    CODE_SIGN_STYLE=Automatic \
    PRODUCT_BUNDLE_IDENTIFIER="com.devicelab.wda.${TEAM_SUFFIX}" \
    test >> "${LOG_FILE}" 2>&1 </dev/null &
  XCODE_PID=$!

  "${PYMOBILE}" usbmux forward 8100 8100 --udid "${UDID}" >> "${LOG_FILE}" 2>&1 </dev/null &
  FWD_8100_PID=$!

  "${PYMOBILE}" usbmux forward 9100 9100 --udid "${UDID}" >> "${LOG_FILE}" 2>&1 </dev/null &
  FWD_9100_PID=$!

  printf '%s\n%s\n%s\n' "${XCODE_PID}" "${FWD_8100_PID}" "${FWD_9100_PID}" > "${PID_FILE}"
  echo "WDA foreground supervisor started for ${MASKED_UDID} on 8100/9100"

  while kill -0 "${XCODE_PID}" 2>/dev/null \
    && kill -0 "${FWD_8100_PID}" 2>/dev/null \
    && kill -0 "${FWD_9100_PID}" 2>/dev/null; do
    sleep 2 &
    wait $! || true
  done

  echo "A WDA child process exited; shutting down supervisor for ${MASKED_UDID}" >&2
  exit 1
fi

nohup /usr/bin/xcodebuild \
  -project "${WDA_PROJECT}" \
  -scheme WebDriverAgentRunner \
  -destination "id=${UDID}" \
  -allowProvisioningUpdates \
  DEVELOPMENT_TEAM="${TEAM_ID}" \
  CODE_SIGN_STYLE=Automatic \
  PRODUCT_BUNDLE_IDENTIFIER="com.devicelab.wda.${TEAM_SUFFIX}" \
  test >> "${LOG_FILE}" 2>&1 </dev/null &
XCODE_PID=$!

nohup "${PYMOBILE}" usbmux forward 8100 8100 --udid "${UDID}" >> "${LOG_FILE}" 2>&1 </dev/null &
FWD_8100_PID=$!

nohup "${PYMOBILE}" usbmux forward 9100 9100 --udid "${UDID}" >> "${LOG_FILE}" 2>&1 </dev/null &
FWD_9100_PID=$!

printf '%s\n%s\n%s\n' "${XCODE_PID}" "${FWD_8100_PID}" "${FWD_9100_PID}" > "${PID_FILE}"

for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 http://127.0.0.1:8100/status 2>/dev/null | grep -q '"ready"[[:space:]]*:[[:space:]]*true' \
    && "${LSOF_BIN}" -i :9100 -sTCP:LISTEN >/dev/null 2>&1; then
    echo "WDA started for ${MASKED_UDID} on 8100/9100"
    exit 0
  fi
  if ! kill -0 "${XCODE_PID}" 2>/dev/null; then
    echo "xcodebuild exited early; inspect ${LOG_FILE}" >&2
    exit 1
  fi
  sleep 1
done

echo "Timed out waiting for WDA ready on 8100/9100; inspect ${LOG_FILE}" >&2
exit 1
