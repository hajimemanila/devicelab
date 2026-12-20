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
STATE_DIR="/tmp/devicelab-wda-state"
DD_ROOT="/tmp/devicelab-wda-dd"
WDA_MAP_FILE="${DEVICELAB_WDA_MAP_FILE:-/tmp/devicelab_wda_map.json}"
WDA_PROJECT="${HOME}/WebDriverAgent/WebDriverAgent.xcodeproj"
PYMOBILE="${HOME}/devicelab/.venv/bin/pymobiledevice3"
IDEVICE_ID="/opt/homebrew/bin/idevice_id"
LSOF_BIN="/usr/sbin/lsof"
POLL_INTERVAL_SEC=5

is_safe_udid() {
  local udid="$1"
  [[ -n "${udid}" && "${udid}" =~ ^[A-Za-z0-9._-]+$ ]]
}

kill_pid_gracefully() {
  local pid="$1"
  [[ -n "${pid}" && "${pid}" =~ ^[0-9]+$ ]] || return 0
  if ! kill -0 "${pid}" 2>/dev/null; then
    return 0
  fi
  kill -TERM "${pid}" 2>/dev/null || true
  local i
  for i in 1 2 3 4 5; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      wait "${pid}" 2>/dev/null || true
      return 0
    fi
    sleep 0.2
  done
  kill -KILL "${pid}" 2>/dev/null || true
  wait "${pid}" 2>/dev/null || true
}

# Clean up any leftover processes from a previous run.
if [[ -d "${STATE_DIR}" ]]; then
  for dev_dir in "${STATE_DIR}"/*; do
    [[ -d "${dev_dir}" ]] || continue
    for pf in pid_xcode pid_fwd_wda pid_fwd_mjpeg; do
      if [[ -f "${dev_dir}/${pf}" ]]; then
        old_pid="$(cat "${dev_dir}/${pf}" 2>/dev/null || true)"
        kill_pid_gracefully "${old_pid}"
      fi
    done
  done
  rm -rf "${STATE_DIR}"
fi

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

TEAM_SUFFIX="${TEAM_ID: -4}"
mkdir -p "${STATE_DIR}" "${DD_ROOT}"
: > "${LOG_FILE}"

CLEANED_UP=0

get_connected_udids() {
  if [[ -n "${TARGET_UDID}" ]]; then
    if is_safe_udid "${TARGET_UDID}"; then
      printf '%s\n' "${TARGET_UDID}"
    fi
    return 0
  fi
  "${IDEVICE_ID}" -l 2>/dev/null | awk 'NF && !seen[$0]++' || true
}

alloc_port_idx() {
  local idx=0
  while true; do
    local used=0
    local dev_dir
    for dev_dir in "${STATE_DIR}"/*; do
      [[ -d "${dev_dir}" && -f "${dev_dir}/port_idx" ]] || continue
      local existing
      existing="$(cat "${dev_dir}/port_idx" 2>/dev/null || true)"
      if [[ "${existing}" == "${idx}" ]]; then
        used=1
        break
      fi
    done
    if [[ "${used}" -eq 0 ]]; then
      printf '%s\n' "${idx}"
      return 0
    fi
    idx=$((idx + 1))
  done
}

write_pid_file() {
  local tmp_pids="${PID_FILE}.tmp.$$"
  : > "${tmp_pids}"
  local dev_dir pf pid
  for dev_dir in "${STATE_DIR}"/*; do
    [[ -d "${dev_dir}" ]] || continue
    for pf in pid_xcode pid_fwd_wda pid_fwd_mjpeg; do
      if [[ -f "${dev_dir}/${pf}" ]]; then
        pid="$(cat "${dev_dir}/${pf}" 2>/dev/null || true)"
        if [[ -n "${pid}" ]]; then
          printf '%s\n' "${pid}" >> "${tmp_pids}"
        fi
      fi
    done
  done
  mv -f "${tmp_pids}" "${PID_FILE}"
}

write_wda_map() {
  local tmp_map="${WDA_MAP_FILE}.tmp.$$"
  local entries_file="${WDA_MAP_FILE}.entries.$$"
  : > "${entries_file}"

  local dev_dir udid idx wda_port mjpeg_port
  for dev_dir in "${STATE_DIR}"/*; do
    [[ -d "${dev_dir}" && -f "${dev_dir}/port_idx" ]] || continue
    udid="$(basename "${dev_dir}")"
    is_safe_udid "${udid}" || continue
    idx="$(cat "${dev_dir}/port_idx" 2>/dev/null || true)"
    wda_port="$(cat "${dev_dir}/wda_port" 2>/dev/null || true)"
    mjpeg_port="$(cat "${dev_dir}/mjpeg_port" 2>/dev/null || true)"
    [[ -n "${idx}" && -n "${wda_port}" && -n "${mjpeg_port}" ]] || continue
    printf '%s\t%s\t%s\t%s\n' "${idx}" "${udid}" "${wda_port}" "${mjpeg_port}" >> "${entries_file}"
  done

  local count=0
  if [[ -s "${entries_file}" ]]; then
    count="$(wc -l < "${entries_file}" | tr -d ' ')"
  fi

  if [[ "${count}" -eq 0 ]]; then
    printf '{}\n' > "${tmp_map}"
  else
    {
      printf '{\n'
      local i=0
      while IFS=$'\t' read -r idx udid wda_port mjpeg_port; do
        i=$((i + 1))
        local comma=","
        if [[ "${i}" -eq "${count}" ]]; then
          comma=""
        fi
        printf '  "%s": {\n' "${udid}"
        printf '    "wda_url": "http://127.0.0.1:%s",\n' "${wda_port}"
        printf '    "mjpeg_url": "http://127.0.0.1:%s"\n' "${mjpeg_port}"
        printf '  }%s\n' "${comma}"
      done < <(sort -n -k1,1 "${entries_file}")
      printf '}\n'
    } > "${tmp_map}"
  fi
  rm -f "${entries_file}"
  mv -f "${tmp_map}" "${WDA_MAP_FILE}"
}

start_device() {
  local udid="$1"
  is_safe_udid "${udid}" || return 0
  local dev_dir="${STATE_DIR}/${udid}"
  if [[ -d "${dev_dir}" ]]; then
    return 0
  fi

  local idx wda_port mjpeg_port dd_path masked
  idx="$(alloc_port_idx)"
  wda_port=$((8100 + idx))
  mjpeg_port=$((9100 + idx))
  dd_path="${DD_ROOT}/${udid}"
  masked="...${udid: -4}"

  mkdir -p "${dev_dir}" "${dd_path}"

  /usr/bin/xcodebuild \
    -project "${WDA_PROJECT}" \
    -scheme WebDriverAgentRunner \
    -destination "id=${udid}" \
    -derivedDataPath "${dd_path}" \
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

  printf '%s\n' "${idx}" > "${dev_dir}/port_idx"
  printf '%s\n' "${wda_port}" > "${dev_dir}/wda_port"
  printf '%s\n' "${mjpeg_port}" > "${dev_dir}/mjpeg_port"
  printf '%s\n' "${xcode_pid}" > "${dev_dir}/pid_xcode"
  printf '%s\n' "${fwd_wda_pid}" > "${dev_dir}/pid_fwd_wda"
  printf '%s\n' "${fwd_mjpeg_pid}" > "${dev_dir}/pid_fwd_mjpeg"

  write_pid_file
  echo "Launched WDA for ${masked} on ${wda_port}/${mjpeg_port} (slot ${idx})"
}

stop_device() {
  local udid="$1"
  local dev_dir="${STATE_DIR}/${udid}"
  [[ -d "${dev_dir}" ]] || return 0
  local masked="...${udid: -4}"
  local pf pid
  for pf in pid_xcode pid_fwd_wda pid_fwd_mjpeg; do
    if [[ -f "${dev_dir}/${pf}" ]]; then
      pid="$(cat "${dev_dir}/${pf}" 2>/dev/null || true)"
      kill_pid_gracefully "${pid}"
    fi
  done
  rm -rf "${dev_dir}"
  write_pid_file
  echo "Stopped WDA for ${masked}"
}

is_device_healthy() {
  local udid="$1"
  local dev_dir="${STATE_DIR}/${udid}"
  [[ -d "${dev_dir}" ]] || return 1
  local pf pid
  for pf in pid_xcode pid_fwd_wda pid_fwd_mjpeg; do
    if [[ ! -f "${dev_dir}/${pf}" ]]; then
      return 1
    fi
    pid="$(cat "${dev_dir}/${pf}" 2>/dev/null || true)"
    if [[ -z "${pid}" ]] || ! kill -0 "${pid}" 2>/dev/null; then
      return 1
    fi
  done
  return 0
}

is_udid_in_list() {
  local needle="$1"
  shift
  local item
  for item in "$@"; do
    if [[ "${item}" == "${needle}" ]]; then
      return 0
    fi
  done
  return 1
}

reconcile_devices() {
  local connected_udids=()
  local line
  while IFS= read -r line; do
    if is_safe_udid "${line}"; then
      connected_udids+=("${line}")
    fi
  done < <(get_connected_udids)

  local map_dirty=0
  local dev_dir managed_udid

  # 1. Stop devices that were disconnected from USB.
  for dev_dir in "${STATE_DIR}"/*; do
    [[ -d "${dev_dir}" ]] || continue
    managed_udid="$(basename "${dev_dir}")"
    if [[ ${#connected_udids[@]} -eq 0 ]] || ! is_udid_in_list "${managed_udid}" "${connected_udids[@]}"; then
      stop_device "${managed_udid}"
      map_dirty=1
    fi
  done

  # 2. Start newly attached devices and self-heal unhealthy managed devices independently.
  if [[ ${#connected_udids[@]} -gt 0 ]]; then
    local udid
    for udid in "${connected_udids[@]}"; do
      if [[ ! -d "${STATE_DIR}/${udid}" ]]; then
        start_device "${udid}"
        map_dirty=1
      elif ! is_device_healthy "${udid}"; then
        echo "Unhealthy WDA child detected for ...${udid: -4}; restarting device only" >&2
        stop_device "${udid}"
        start_device "${udid}"
        map_dirty=1
      fi
    done
  fi

  if [[ "${map_dirty}" -eq 1 || ! -f "${WDA_MAP_FILE}" ]]; then
    write_wda_map
  fi
}

cleanup() {
  if [[ "${CLEANED_UP}" -eq 1 ]]; then
    return 0
  fi
  CLEANED_UP=1
  if [[ -d "${STATE_DIR}" ]]; then
    local dev_dir udid
    for dev_dir in "${STATE_DIR}"/*; do
      [[ -d "${dev_dir}" ]] || continue
      udid="$(basename "${dev_dir}")"
      stop_device "${udid}"
    done
    rm -rf "${STATE_DIR}"
  fi
  rm -f "${PID_FILE}" "${WDA_MAP_FILE}"
}

if [[ "${FOREGROUND}" -eq 1 ]]; then
  trap 'cleanup; exit 0' TERM INT
  trap 'cleanup' EXIT
  write_wda_map
  while true; do
    reconcile_devices
    sleep "${POLL_INTERVAL_SEC}" &
    wait $! || true
  done
fi

# Non-foreground mode: launch currently connected devices once and wait for readiness.
reconcile_devices
managed_count=0
for dev_dir in "${STATE_DIR}"/*; do
  [[ -d "${dev_dir}" ]] || continue
  managed_count=$((managed_count + 1))
done
if [[ "${managed_count}" -eq 0 ]]; then
  rm -f "${WDA_MAP_FILE}"
  echo "No connected iOS device found via idevice_id" >&2
  exit 1
fi

for _ in $(seq 1 60); do
  all_ready=1
  any_dead=0
  for dev_dir in "${STATE_DIR}"/*; do
    [[ -d "${dev_dir}" ]] || continue
    udid="$(basename "${dev_dir}")"
    wda_port="$(cat "${dev_dir}/wda_port" 2>/dev/null || true)"
    mjpeg_port="$(cat "${dev_dir}/mjpeg_port" 2>/dev/null || true)"
    xcode_pid="$(cat "${dev_dir}/pid_xcode" 2>/dev/null || true)"
    if [[ -z "${xcode_pid}" ]] || ! kill -0 "${xcode_pid}" 2>/dev/null; then
      any_dead=1
      break
    fi
    if ! curl -fsS --max-time 2 "http://127.0.0.1:${wda_port}/status" 2>/dev/null | grep -q '"ready"[[:space:]]*:[[:space:]]*true' \
      || ! "${LSOF_BIN}" -i ":${mjpeg_port}" -sTCP:LISTEN >/dev/null 2>&1; then
      all_ready=0
      break
    fi
  done
  if [[ "${any_dead}" -eq 1 ]]; then
    echo "xcodebuild exited early; inspect ${LOG_FILE}" >&2
    cleanup
    exit 1
  fi
  if [[ "${all_ready}" -eq 1 ]]; then
    echo "All WDA instances ready (${managed_count} device(s))"
    exit 0
  fi
  sleep 1
done

echo "Timed out waiting for WDA ready; inspect ${LOG_FILE}" >&2
cleanup
exit 1
