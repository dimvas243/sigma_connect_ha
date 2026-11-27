# Experimental native IXION TCP transport

This is a standalone read-only client, not yet wired into Home Assistant. The existing HTTP integration and configuration remain unchanged.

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

The current status framing assumes a PARMASK start and a complete THERM final line, as observed on firmware 10.3. Other firmware, optional alarm fields appearing after THERM, alternate encodings, unexpected unsolicited frames and multi-PIN sessions require further validation. Partition state bytes are deliberately not interpreted yet. No alarm controls, history queries, reconnect scheduling or Home Assistant configuration changes are implemented.

TCP is unencrypted; use only on a trusted local network. Never expose the panel port to the internet. Use only authorized keypad credentials.

## Tests

From the repository root, run:

```sh
python -m unittest discover -s tests -p test_native_tcp.py -v
```

The tests use a loopback TCP simulator with synthetic credentials and identifier. They cover handshake, repeated requests, partition mismatch, masks, zone names, fragmented responses, authentication rejection, timeout, disconnect and cancellation. They do not establish hardware compatibility.

## Next steps

1. Run simulator tests and test the new client against firmware 10.3.
2. Add fixed-period two-second polling, reconnect backoff and explicit multi-PIN handling.
3. Integrate as an optional transport while preserving existing entity IDs and HTTP compatibility.
4. Validate alarm status, history and controls independently before enabling them.
