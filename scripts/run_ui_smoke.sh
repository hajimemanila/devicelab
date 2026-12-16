#!/usr/bin/env bash
set -euo pipefail

TARGET="${1:-all}"
SHARDS="${2:-3}"

case "$TARGET" in
  core) MARKER="ui_core" ;;
  qa) MARKER="ui_qa" ;;
  all) MARKER="ui" ;;
  *)
    echo "Usage: $0 [core|qa|all] [shards]" >&2
    exit 2
    ;;
esac

if ! [[ "$SHARDS" =~ ^[0-9]+$ ]] || [ "$SHARDS" -lt 1 ]; then
  echo "Invalid shard count: $SHARDS (must be integer >= 1)" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -x "/Users/hajimenakagawa/devicelab/.venv/bin/python" ]; then
  PYTHON_BIN="/Users/hajimenakagawa/devicelab/.venv/bin/python"
elif [ -x "$REPO_ROOT/.venv/bin/python" ]; then
  PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3)"
fi

export DEVICELAB_DRIVER=mock
cd "$REPO_ROOT"

NODES=()
while IFS= read -r line; do
  if [ -n "$line" ]; then
    NODES+=("$line")
  fi
done < <(
  "$PYTHON_BIN" -m pytest --collect-only -q -m "$MARKER" | "$PYTHON_BIN" -c '
import sys
for raw in sys.stdin:
    line = raw.strip()
    if line.startswith("tests/") and "::" in line:
        print(line)
'
)

TOTAL="${#NODES[@]}"
if [ "$TOTAL" -eq 0 ]; then
  echo "No tests collected for marker '$MARKER'" >&2
  exit 1
fi

EFFECTIVE_SHARDS="$SHARDS"
if [ "$EFFECTIVE_SHARDS" -gt "$TOTAL" ]; then
  EFFECTIVE_SHARDS="$TOTAL"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Running $TOTAL tests for marker '$MARKER' across $EFFECTIVE_SHARDS parallel shard(s)..."

PIDS=()
for ((s = 1; s <= EFFECTIVE_SHARDS; s++)); do
  SHARD_NODES=()
  idx=$((s - 1))
  while [ "$idx" -lt "$TOTAL" ]; do
    SHARD_NODES+=("${NODES[$idx]}")
    idx=$((idx + EFFECTIVE_SHARDS))
  done
  (
    "$PYTHON_BIN" -m pytest -q "${SHARD_NODES[@]}" >"$TMP_DIR/shard_$s.log" 2>&1
  ) &
  PIDS+=("$!")
done

FAILED=0
for ((s = 1; s <= EFFECTIVE_SHARDS; s++)); do
  pid="${PIDS[$((s - 1))]}"
  if ! wait "$pid"; then
    FAILED=1
  fi
done

for ((s = 1; s <= EFFECTIVE_SHARDS; s++)); do
  echo "=== Shard $s/$EFFECTIVE_SHARDS ($MARKER) ==="
  cat "$TMP_DIR/shard_$s.log"
done

if [ "$FAILED" -ne 0 ]; then
  echo "UI smoke ($TARGET / $MARKER) FAILED across $EFFECTIVE_SHARDS shards ($TOTAL collected)." >&2
  exit 1
fi

echo "UI smoke ($TARGET / $MARKER) PASSED: $TOTAL tests across $EFFECTIVE_SHARDS shards."
