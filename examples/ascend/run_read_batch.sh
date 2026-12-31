#!/usr/bin/env bash
# Start both ACLSHMEM ranks on a freshly prepared URMA queue. Never change SSD ownership.
set -euo pipefail
if (( $# != 5 )); then
    echo "usage: $0 FIRST_BLOCK REFERENCE COUNTS MODES ITERATIONS" >&2
    exit 2
fi
: "${DEVICE:?}" "${PEER_DEVICE:?}" "${SHMEM_UID_SESSION_ID:?}" "${ENDPOINT:?}"
: "${CPU_UDMA:?}" "${PHYSICAL_DEVICE:?}" "${NPU_EID:?}"
root=$(cd "$(dirname "$0")/../.." && pwd)
exe=${BUILD:-"$root/build/ascend"}/read_batch
if [[ "$DEVICE" == "$PEER_DEVICE" || ! -x "$exe" || ! -r "$ENDPOINT" || ! -r "$2" ]]; then
    echo "Check distinct devices, read_batch executable, endpoint and reference file." >&2
    exit 2
fi
args=("tcp://$SHMEM_UID_SESSION_ID" "$ENDPOINT" "$CPU_UDMA" "$PHYSICAL_DEVICE" "$NPU_EID" "$@")
"$exe" 1 "$PEER_DEVICE" "${args[@]}" &
peer=$!
trap 'kill "$peer" 2>/dev/null || true' EXIT
"$exe" 0 "$DEVICE" "${args[@]}"
wait "$peer"
trap - EXIT
