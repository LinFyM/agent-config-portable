#!/bin/sh
# Use as ExecStopPost. The optional delivery command owns its delivery receipt.
set -eu

if [ "$#" -lt 1 ]; then
    echo "usage: record-systemd-exit.sh ATTEMPT_DIRECTORY [DELIVERY_COMMAND ...]" >&2
    exit 2
fi
attempt_dir=$1
shift
: "${INVOCATION_ID:?expected a systemd service invocation}"
: "${SERVICE_RESULT:?expected systemd ExecStopPost service result}"

umask 077
pending=$(mktemp -- "$attempt_dir/.exit.XXXXXXXX")
trap 'rm -f -- "$pending"' 0
printf 'invocation_id=%s\nservice_result=%s\nexit_code=%s\nexit_status=%s\n' \
    "$INVOCATION_ID" "$SERVICE_RESULT" "${EXIT_CODE:-unknown}" "${EXIT_STATUS:-unknown}" > "$pending"

record=$attempt_dir/exit.status
if ! ln -- "$pending" "$record" 2>/dev/null; then
    if ! cmp -s -- "$pending" "$record"; then
        echo "cannot publish this terminal outcome at $record" >&2
        exit 1
    fi
fi
if [ "$#" -gt 0 ]; then
    "$@"
fi
