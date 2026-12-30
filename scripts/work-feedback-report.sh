#!/bin/sh
# Run from the operator's Mac. Only the aggregate JSON leaves the Brain server.
set -eu
umask 077
host=${1:-${SERVER:-}}
if [ -z "$host" ]; then
    printf "Brain SSH destination (user@host or SSH alias) " >&2
    read -r host
fi
case "$host" in
    ""|-*|*[[:space:]]*) echo 'Enter just the SSH destination.' >&2; exit 1 ;;
esac
report=$(ssh -T -a -x -o ClearAllForwardings=yes -o ServerAliveInterval=20 -o ServerAliveCountMax=9 \
    "$host" 'docker exec -i -w /app mem-orchestrator python -' <<'PY'
import contextlib, json, logging, os, sys
logging.disable(logging.CRITICAL)
try:
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        from intelligence_work_feedback import installation_report
        data = installation_report()
    print(json.dumps(data, indent=2))
except Exception as exc:
    sys.exit("Cannot read task feedback. Check deployment and migration 0154. " + type(exc).__name__)
PY
)
case "$report" in
    '{'*'}') ;;
    *) echo 'Unexpected SSH output. No report saved.' >&2; exit 1 ;;
esac
file="$HOME/Downloads/brain-work-feedback-$(date -u +%Y%m%dT%H%M%SZ).json"
set -C
printf '%s\n' "$report" > "$file"
printf 'Saved %s\n' "$file"
