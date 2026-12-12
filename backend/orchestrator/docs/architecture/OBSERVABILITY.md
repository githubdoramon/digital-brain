# Observability hooks

The orchestrator retains provider-neutral instrumentation hooks in
`observability/instrumentation.py`. They are inactive: they collect and export
no traces or metrics. Existing local logging and diagnostics remain independent.
A future provider must preserve privacy: never export prompts, outputs, tool
arguments or results, user or conversation identifiers, or credentials.

### System log stream

The web viewer merges live and historical entries by service, full event
timestamp and service-local ID. A service restart may reuse IDs. The viewer
marks a stream connected after receiving data or a heartbeat. Both services
send keep-alives every five seconds. Thirty seconds of silence aborts the
connection and starts reconnection. Returning to the tab also renews the
streams unless paused. The orchestrator connection refreshes service versions.
Exports record the download time, latest visible entry and version check time.
Earlier entries can span deployments. The version header describes the latest
check, not the build that produced every individual entry.
