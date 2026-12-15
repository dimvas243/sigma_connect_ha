# Experimental Sigma Cloud probe

This standalone read-only experiment is based on the S-Mobile Cloud 1.7.2 application bundle. It is not a Home Assistant transport yet. Use only your own authorized account. The account owner has validated live authentication, snapshots, push events, and history retrieval.

## Run

```sh
python3 -m venv .venv-cloud
source .venv-cloud/bin/activate
python -m pip install -r scripts/requirements-cloud.txt
python scripts/test_sigma_cloud.py --duration 120
```

Enter your cloud account email and password interactively. Do not enter the keypad PIN instead of the cloud password. TLS verification remains enabled. The script does one login, reads user/userInfo, then connects with a token query parameter. No automatic reconnect or command submission. Keep the environment separate from Home Assistant because the app uses Engine.IO 3 / Socket.IO protocol 4 (legacy Python client generation).

The snapshot and change messages print numeric protocol codes without interpreting them. Panel serials, names, credentials and tokens are omitted. Test with your system disarmed by opening and closing a known door. A successful login alone does not establish that the socket or push events work. If the connection fails, share only the redacted stage/error output. Stop with Ctrl+C. Do not enable HTTP or socket debug logging because URLs can contain tokens.

The server is external and undocumented for this use; compatibility, account session interactions, and event delivery must be validated before any integration work. The probe does not alter the local TCP integration or its dependencies.

## Extended diagnostics

The probe now timestamps messages and reports schema paths and types from the login response, initial snapshot and every incoming Socket.IO application EVENT packet. New fields or newly observed types/allowlisted numeric candidate values are printed once per source. Unknown string values are not printed; sensitive field subtrees and non-field-shaped keys are redacted. This is schema discovery, not a raw payload dump or a guarantee of anonymization: review output before sharing. Panel numbers are assigned from the snapshot order and are not persistent identifiers.

The observer uses the private AsyncClient._handle_event(namespace, id, data) hook in the pinned python-socketio 4.6.1 implementation and delegates to the original handler, preserving its dispatch and acknowledgement behavior. It does not subscribe to mobile push notifications or expose Engine.IO heartbeat packets. Do not upgrade the pinned protocol dependencies without checking this hook.

Example longer run:

```sh
python scripts/test_sigma_cloud.py --duration 3600 | tee cloud-diagnostics.log
```

The SUMMARY line includes the reason for stopping, measured connected duration, application event count and counts by event type. A disconnect before the requested duration is reported as a failure. No automatic reconnect is attempted. Observe normal system activity; do not intentionally interrupt mains power or alarm protection merely to generate diagnostics.

The initial basic probe has been exercised against two live panels by the account owner. An extended one-hour run completed normally (3600.054 seconds, 297 change events). No power event was observed in the Socket.IO stream; the history API returned the tested power failure and restoration.

## Cloud history diagnostics

```sh
python scripts/test_sigma_cloud_history.py --check-online
python scripts/test_sigma_cloud_history.py --date 2026-12-15 --kind events --local-date-only
python scripts/test_sigma_cloud_history.py --kind events --watch 60 --duration 3600
```

The first command reads event and action history across all discovered partitions. Connectivity checks are optional and report HTTP status, content type and body size without dumping the body. An accepted checkOnline request is not proof of panel availability. History requests continue after individual failures. The live test established that history type 1 contains power failure/restoration (31/32) and LAN failure/restoration (59/61). Icon 37 is not yet identified; do not infer its meaning. No live battery voltage field has been identified.

The server returned earlier days despite an ISO date filter, so date semantics are unverified. Local date filtering is explicit and only filters the returned records. Watch mode uses one authentication and a minimum 60-second sweep interval, for a bounded diagnostic run. Baseline records are distinguished from new records. Deduplication uses panel/partition/type and date/time/icon multiplicity, since no stable record ID was observed. It may miss distinct same-minute records if the server truncates or replaces history; there is no persistence across runs. Last recorded mains event is historical evidence, not live power telemetry; missing or ambiguous records must not imply healthy power. No automatic reauthentication is implemented. No alarm controls or notification registration are performed.
