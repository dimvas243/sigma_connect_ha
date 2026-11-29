# Experimental native IXION TCP transport

Native TCP is an experimental opt-in Home Assistant transport. HTTP remains the default.

## Observed on AEOLUS firmware 10.3

- Local TCP port 5052, ID prompt, date in DD-MM-YYYY format, version acknowledgement, then keypad PIN.
- Authentication returns a status table. The same authenticated connection accepts repeated partition and status requests.
- Commands verified on hardware in standalone experiments: status, partition=N, zones=N, unique.
- Zone masks are partition-specific. Bit 0 of the rightmost byte represents zone 1. Preserve shared zones and raw bypass/open flags separately.
- Zone descriptions use UTF-8 and may include mixed Greek/Latin characters.
- Typical observed partition response times were about 0.3–0.7 seconds including experimental framing delays.
- Approximately two-second cycles worked in short experiments, including concurrent S-Mobile Cloud use. Long-term stability remains unverified.
- Passive listening did not produce unsolicited updates in the observed test.

## Scope and limitations

The client uses asyncio streams, serializes transactions, closes the connection on timeout, cancellation or invalid response, and never automatically retries authentication. It does not log raw replies, PINs or hardware identifiers.

The current status framing assumes a PARMASK start and a complete THERM final line, as observed on firmware 10.3. Other firmware, optional alarm fields appearing after THERM, alternate encodings, unexpected unsolicited frames and independent PIN sessions require hardware validation. Partition state bytes are decoded; arm, perimeter, disarm and zone bypass controls have been verified on AEOLUS 10.3. History queries have been verified for actions and empty event pages. TcpPoller implements reconnect scheduling for shared or separate authorized PINs.

TCP is unencrypted; use only on a trusted local network. Never expose the panel port to the internet. Use only authorized keypad credentials.

## Tests

From the repository root, run:

```sh
python -m unittest discover -s tests -p test_native_tcp.py -v
```

The tests use a loopback TCP simulator with synthetic credentials and identifier. They cover handshake, repeated requests, partition mismatch, masks, zone names, fragmented responses, authentication rejection, timeout, disconnect and cancellation. They do not establish hardware compatibility.

## Next steps

1. Hardware validation on firmware 10.3 completed: 1799 cycles, 3598 requests, zero overruns, 445 ms mean latency in the one-hour test.
2. Validate the new recovery service; independent PIN switching requires hardware validation.
3. Integrate as an optional transport while preserving existing entity IDs and HTTP compatibility.
4. Validate alarm status, history and controls independently before enabling them.

## Recovery validation

The poller targets a two-second total sweep, retries transport failures with 5–120 second exponential backoff and waits at least 15 seconds for busy responses. Explicit authentication rejection stops the iterator. Only a complete successful sweep resets backoff. The consumer must close the iterator and treat missing data as unavailable until refreshed.

Run the simulator tests again, then use the live diagnostic with the --recover option and explicit partition selection. Temporarily interrupt the test computer's LAN connection, not the panel or monitoring service, and restore it. Verify unavailable and restored messages. Do not intentionally submit an incorrect PIN on hardware; use the simulator for that case.

## Experimental Home Assistant integration

Install the feature/native-tcp branch in a test HA installation, or back up the existing integration folder before replacing it. In the existing Sigma Alarm entry's Configure dialog, enable Native TCP (experimental), enter the correct keypad PIN, leave the second PIN blank or identical for shared access, or configure a different valid second PIN for experimental independent access, save to reload the integration automatically. Do not add a second entry for the same panel during testing.

TCP uses port 5052 and a configurable 1–60 second sweep (default 2 seconds), independent of the HTTP interval. The optional partition device names default to Sigma Alarm Partition 1 and Sigma Alarm Partition 2; changing these labels does not change device identifiers. Saving options reloads the integration automatically. It discovers partitions 1 and 2 from the panel, omitting partition 2 when a valid status response reports no configured zones and keeps existing alarm and sensor naming conventions. Zone identifiers and names must be compared against existing HTTP registry entries: differences in panel-provided labels or number formatting may result in new sensor entities. New bypass switches and opening binary sensors are deliberately separate from the legacy read-only sensors. Native entities are grouped under partition child devices. The parent reports the firmware version obtained from the TCP handshake. Panel model and IXION module version are read from the existing HTTP login page in HTTP mode or during an enabled hybrid power read; pure TCP makes no HTTP requests, and unknown metadata is not invented.

Battery and AC sensors are unavailable by default in native TCP mode. An experimental, explicitly opt-in HTTP power scraper on port 5053 runs between complete TCP sweeps: it closes TCP, waits one second, reads power for partition 1, logs out and closes HTTP, waits one second, then reconnects TCP and refreshes every partition. The settling delay applies even if the HTTP power read fails and does not depend on the TCP polling interval. It waits 60 seconds between completed HTTP reads. Alarm entities retain their last known states and logical connectivity during the planned handoff; these are cached readings, not live monitoring. Arm/disarm, bypass and history requests are blocked until every configured partition has a fresh TCP sample. An actual reconnect or polling failure marks partition entities unavailable and triggers normal recovery. Intentional interruptions do not count as TCP failures or recoveries. Incomplete power pages are retried up to three times in the same HTTP session, with one-second delays and no repeated credential submissions. Each power value retains its last successful reading for up to five minutes; afterward it becomes unavailable until refreshed. The handoff introduces monitoring gaps and still requires hardware validation. Leave it disabled unless verified. Independent partition PINs are experimental: one authenticated TCP session at a time, with a one-second delay when switching PINs. Polling alternates partition order to reuse the active PIN session at the start of the next sweep. A rejected PIN stops authentication attempts until reload. Separate-PIN hardware validation is still outstanding. More than two partitions and triggered frame verification remain unsupported. Each discovered partition has separate Last Event and Last Action sensors, refreshed approximately every 60 seconds, one latest page per sweep. Older pages remain available via the get_history service. History failures normally back off for ten minutes; a new alarm state or verified action may request an earlier refresh. The panel-local timestamps are not assigned a timezone. No automatic fallback or replay of control commands occurs. On authentication rejection correct the PIN and reload. To revert, turn off Native TCP in Configure and save. Keep the upstream HTTP configuration intact.

Test setup, entity availability, both partitions, disarm/arm status, bypass switches, network interruption and reload/unload on a test installation before production deployment. HA-level automated tests are available; hardware validation of registry migration remains outstanding.

Per-poll latency and last-success timestamp sensors are disabled by default to reduce Recorder traffic. Existing installations must disable these previously enabled entities manually if history is not wanted. Connectivity attributes no longer include the per-poll successful sample counter. Failure and recovery counters remain enabled. Previously registered empty partition entities/devices are not automatically deleted; remove them from Home Assistant after confirming the partition is unused.


## Legacy entities and failure logs

Native TCP disables legacy alarm-status, zone-status and zone-bypass sensors by default. Their unique IDs remain unchanged for backward compatibility. New installs use native alarm control panels, opening binary sensors and bypass switches. Existing registry entries retain their enabled/disabled settings; disable redundant entities manually if desired. HTTP defaults are unchanged.

The TCP poller logs failures with phase (connect, status, reconnect, reconnect_after_http or reconnect_after_history), partition when known, sanitized exception reason, elapsed time, consecutive failures and retry delay. A complete recovery logs one informational summary per incident. Authentication rejection logs an error and does not retry. Setup, command, history and HTTP power failures also report sanitized reasons. Routine successful polls and planned HTTP handoffs do not generate logs. No credentials or raw panel responses are included.
