#!/usr/bin/env bash
set -euo pipefail

FOREGROUND=0
TARGET_UDID=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --foreground)
      FOREGROUND=1
      shift
      ;;
    --udid)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "Missing value for --udid" >&2
        exit 2
      fi
      TARGET_UDID="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

PID_FILE="/tmp/devicelab-wda.pids"
LOG_FILE="/tmp/devicelab-wda.log"
WDA_MAP_FILE="${DEVICELAB_WDA_MAP_FILE:-/tmp/devicelab_wda_map.json}"
WDA_PROJECT="${HOME}/WebDriverAgent/WebDriverAgent.xcodeproj"
PYMOBILE="${HOME}/devicelab/.venv/bin/pymobiledevice3"
IDEVICE_ID="/opt/homebrew/bin/idevice_id"
LSOF_BIN="/usr/sbin/lsof"

if [[ -f "${PID_FILE}" ]]; then
  while IFS= read -r pid; do
    if [[ -n "${pid}" ]]; then
      kill "${pid}" 2>/dev/null || true
    fi
  done < "${PID_FILE}"
  rm -f "${PID_FILE}"
fi

pkill -f "[p]ymobiledevice3 usbmux forward [0-9]+ (8100|9100)" 2>/dev/null || true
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

if [[ -z "${TEAM_ID}" ]]; then
  echo "Failed to extract Apple Development Team ID from keychain" >&2
  exit 1
fi

UDIDS=()
if [[ -n "${TARGET_UDID}" ]]; then
  UDIDS=("${TARGET_UDID}")
else
  while IFS= read -r line; do
    if [[ -n "${line}" ]]; then
      UDIDS+=("${line}")
    fi
  done < <("${IDEVICE_ID}" -l 2>/dev/null | awk '!seen[$0]++' || true)
fi

if [[ ${#UDIDS[@]} -eq 0 ]]; then
  rm -f "${WDA_MAP_FILE}"
  if [[ "${FOREGROUND}" -eq 1 ]]; then
    echo "No connected iOS device found via idevice_id; exiting for launchd retry"
    exit 0
  fi
  echo "No connected iOS device found via idevice_id" >&2
  exit 1
fi

TEAM_SUFFIX="${TEAM_ID: -4}"
: > "${LOG_FILE}"

ALL_PIDS=()
XCODE_PIDS=()
WDA_PORTS=()
MJPEG_PORTS=()

cleanup() {
  for p in "${ALL_PIDS[@]:-}"; do
    if [[ -n "${p}" ]]; then
      kill "${p}" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  rm -f "${PID_FILE}" "${WDA_MAP_FILE}"
}

write_wda_map() {
  local tmp_map="${WDA_MAP_FILE}.tmp.$$"
  {
    printf '{\n'
    local idx
    for idx in "${!UDIDS[@]}"; do
      local comma=","
      if [[ "${idx}" -eq $((${#UDIDS[@]} - 1)) ]]; then
        comma=""
      fi
      printf '  "%s": {\n' "${UDIDS[$idx]}"
      printf '    "wda_url": "http://127.0.0.1:%s",\n' "${WDA_PORTS[$idx]}"
      printf '    "mjpeg_url": "http://127.0.0.1:%s"\n' "${MJPEG_PORTS[$idx]}"
      printf '  }%s\n' "${comma}"
    done
    printf '}\n'
  } > "${tmp_map}"
  mv -f "${tmp_map}" "${WDA_MAP_FILE}"
}

launch_device_wda() {
  local udid="$1"
  local wda_port="$2"
  local mjpeg_port="$3"
  local masked="...${udid: -4}"

  /usr/bin/xcodebuild \
    -project "${WDA_PROJECT}" \
    -scheme WebDriverAgentRunner \
    -destination "id=${udid}" \
    -allowProvisioningUpdates \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    CODE_SIGN_STYLE=Automatic \
    PRODUCT_BUNDLE_IDENTIFIER="com.devicelab.wda.${TEAM_SUFFIX}" \
    test >> "${LOG_FILE}" 2>&1 </dev/null &
  local xcode_pid=$!

  "${PYMOBILE}" usbmux forward "${wda_port}" 8100 --udid "${udid}" >> "${LOG_FILE}" 2>&1 </dev/null &
  local fwd_wda_pid=$!

  "${PYMOBILE}" usbmux forward "${mjpeg_port}" 9100 --udid "${udid}" >> "${LOG_FILE}" 2>&1 </dev/null &
  local fwd_mjpeg_pid=$!

  XCODE_PIDS+=("${xcode_pid}")
  ALL_PIDS+=("${xcode_pid}" "${fwd_wda_pid}" "${fwd_mjpeg_pid}")
  WDA_PORTS+=("${wda_port}")
  MJPEG_PORTS+=("${mjpeg_port}")
  echo "Launched WDA for ${masked} on ${wda_port}/${mjpeg_port}"
}

if [[ "${FOREGROUND}" -eq 1 ]]; then
  trap 'cleanup; exit 0' TERM INT
  trap 'cleanup' EXIT
fi

for idx in "${!UDIDS[@]}"; do
  launch_device_wda "${UDIDS[$idx]}" "$((8100 + idx))" "$((9100 + idx))"
done

printf '%s\n' "${ALL_PIDS[@]}" > "${PID_FILE}"
write_wda_map

if [[ "${FOREGROUND}" -eq 1 ]]; then
  while true; do
    for pid in "${ALL_PIDS[@]}"; do
      if ! kill -0 "${pid}" 2>/dev/null; then
        echo "A WDA child process (${pid}) exited; shutting down supervisor" >&2
        exit 1
      fi
    done
    sleep 2 &
    wait $! || true
  done
fi

for _ in $(seq 1 60); do
  all_ready=1
  for idx in "${!UDIDS[@]}"; do
    wda_port="${WDA_PORTS[$idx]}"
    mjpeg_port="${MJPEG_PORTS[$idx]}"
    if ! curl -fsS --max-time 2 "http://127.0.0.1:${wda_port}/status" 2>/dev/null | grep -q '"ready"[[:space:]]*:[[:space:]]*true' \
      || ! "${LSOF_BIN}" -i ":${mjpeg_port}" -sTCP:LISTEN >/dev/null 2>&1; then
      all_ready=0
      break
    fi
  done
  if [[ "${all_ready}" -eq 1 ]]; then
    echo "All WDA instances ready (${#UDIDS[@]} device(s))"
    exit 0
  fi
  for xpid in "${XCODE_PIDS[@]}"; do
    if ! kill -0 "${xpid}" 2>/dev/null; then
      echo "xcodebuild exited early; inspect ${LOG_FILE}" >&2
      cleanup
      exit 1
    fi
  done
  sleep 1
done

echo "Timed out waiting for WDA ready; inspect ${LOG_FILE}" >&2
cleanup
exit 1
