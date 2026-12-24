# Agent runbook for SigCapHA 0.4.0

Let Home Assistant hold the continuous stream and apply the rules. An agent can configure a run, monitor it and archive events from a separate machine. Pick **one owner** for arming and changing rules, especially when a startup automation is present. Collectors can download closed events independently. Never open a second instrument stream to check progress.

## Firmware maintenance

Use the [native update procedure](FIRMWARE.md#automation-and-agent-checks). Check `firmware_updating` in `sigcap.capture_status` before arming. Keep the USB key out of jobs and action payloads. Save the original rules before disarming and rearm only after verifying the new version.

## First automated test

Use [the setup and credentials guide](CAPTURES.md#connect-a-windows-or-linux-client). Run from the extracted repository. Substitute `py -3` or `python3` as needed. Each command below is a separate step with a check before continuing.

1. Run `python examples/capture.py capture_status`. Select the **exact** MAC in `devices`. Stop if missing or ambiguous. Wait for HA startup to finish before declaring an entry missing. Require `configured: true`, `state: disarmed` and no active ID for this test. Use its `config_entry_id` wherever `ENTRY_ID` appears.
2. Run `python examples/capture.py storage_status --entry ENTRY_ID`. Export important recordings before testing. The [retention policy](CAPTURES.md#storage-limits-and-automatic-cleanup) applies to manual writes too.
3. Run `python examples/capture.py arm_capture --entry ENTRY_ID --rules examples/manual.json`. Poll `python examples/capture.py capture_status --entry ENTRY_ID` about once a second until `armed` with five seconds buffered. If not ready after 30 seconds, inspect state and errors before continuing.
4. Run `python examples/capture.py start_capture --entry ENTRY_ID`. Wait for `recording`, save its `event_id`, let several seconds pass, then run `python examples/capture.py stop_capture --entry ENTRY_ID`. The example has a 60-second cap.
5. Poll for the matching `last_capture.event_id` or find the closed row via `python examples/capture.py list_captures --entry ENTRY_ID`. Require `complete`, `reason: manual` and five seconds of lead for this test. Disarm only your own test via `python examples/capture.py disarm_capture --entry ENTRY_ID`.
6. Run `python examples/capture.py download --entry ENTRY_ID --event EVENT_ID --out captures`. Run `python examples/inspect_capture.py captures/EVENT_ID` with [NumPy installed](ANALYSIS.md#check-and-reconstruct-an-event). Match the ID and pair count, then record success. Clear temporary credentials when done.

## Recorder state diagram

```mermaid
stateDiagram-v2
    [*] --> disarmed
    disarmed --> connecting : arm
    connecting --> priming : receiving frames
    priming --> armed : prehistory full
    priming --> recording : early trigger
    armed --> recording : rule or manual start
    recording --> post_trigger : end matched with tail
    recording --> finished : stop, end or limit
    post_trigger --> finished : tail done, stop or limit
    finished --> waiting_clear : start still active or unknown
    waiting_clear --> armed : start false and buffer full
    waiting_clear --> recording : manual override
    finished --> armed : ready
    finished --> priming : short buffer
    connecting --> retrying : stream unavailable
    recording --> finished : interruption
    finished --> retrying : stream lost
    retrying --> connecting : backoff elapsed
    retrying --> disarmed : disarm
    connecting --> error : repeated allocation failures
    recording --> error : storage failure
    error --> connecting : explicit rearm
    armed --> disarmed : disarm
```

The diagram shows common paths. At any live phase, disarming closes the stream and attempts to mark an open event interrupted. Loss of connection can also occur while priming, armed, waiting or recording a tail. Recovery clears prehistory. A level already true on connection can trigger before `armed` is ever observed. An early trigger can succeed with only partial lead.

| Observed state | Agent decision |
|---|---|
| `disarmed` | Check identity, configuration, ownership and disk. Arm once if authorised. |
| `connecting`, `priming` | Wait and monitor `buffer_seconds`. A manual start in priming accepts partial history. |
| `armed` | Wait for the rule or issue one authorised manual start. |
| `recording`, `post_trigger` | Track the active ID. A manual stop closes on the next frame, bypassing any remaining tail. |
| `finished` | Transient notification. Match the ID and queue the closed event. Polling may miss this phase. |
| `waiting_clear` | Wait for a valid false start reading. Manual start can override the latch. |
| `retrying` | Respect HA’s 15, 30, 60, 120, 240, then 300 second delays. No new arm loop. Check interruptions and delivery lag. |
| `error` | Stop automatic commands, preserve evidence and alert the operator. Follow [recovery](CAPTURES.md#troubleshooting) before explicit rearm. |

## Request and response examples

For the [eight actions and field definitions](CAPTURES.md#actions-for-agents), POST to the HA origin with `Authorization: Bearer <token>` and `Content-Type: application/json`. Use [Home Assistant REST response data](https://developers.home-assistant.io/docs/api/rest/) with `?return_response`. The examples below use fictitious IDs. Status and list responses show selected fields. The Python client prints the value of `service_response` directly.

**Discover** — POST `/api/services/sigcap/capture_status?return_response` with `{}`. Pass `{"config_entry_id":"ENTRY_ID"}` to get one status object directly instead of a `devices` array.

```json
{
  "changed_states": [],
  "service_response": {
    "devices": [{
      "config_entry_id": "ENTRY_ID", "mac": "00112233ABCD",
      "configured": true, "state": "disarmed", "pending": null,
      "event_id": null, "last_capture": null, "buffer_seconds": 0,
      "interruptions": 0, "error": null,
      "storage_limits": {"global_limit_mib": 8192, "device_limit_mib": 4096, "capture_limit": 100}
    }]
  }
}
```

**Arm** — POST `/api/services/sigcap/arm_capture?return_response` with the following body. For automatic monitoring, combine the entry ID with the contents of [heating.json](examples/heating.json) instead. Keep the entry out of files passed to the client's `--rules` option.

```json
{"config_entry_id":"ENTRY_ID","start_source":"manual","end_source":"manual","rate":20000,"pre_seconds":5,"max_seconds":60}
```

The returned status may say `connecting`. Repeating the identical validated configuration while running is safe. A different configuration requires disarming. Never disarm someone else’s active run. For start, stop, disarm and storage status send only `config_entry_id`. Start or stop can set `pending` to `start` or `stop` until another frame arrives. After an ambiguous timeout, read status and list events before retrying any command.

**List** — POST `/api/services/sigcap/list_captures?return_response` with `{"config_entry_id":"ENTRY_ID","limit":100}`. Example `service_response` excerpt for the manual test follows.

```json
{
  "captures": [{
    "event_id":"0123456789abcdef0123456789abcdef", "config_entry_id":"ENTRY_ID",
    "result":"complete", "reason":"manual", "rate":20000, "pairs":160000,
    "full_lead":true, "lead_seconds":5, "calibrated":true, "utc_uncertain":false,
    "part_count":2,
    "manifest_url":"/api/sigcap/captures/ENTRY_ID/0123456789abcdef0123456789abcdef/event.json"
  }]
}
```

**Download** — GET the relative `manifest_url` on the same authenticated HA origin. Verify the entry, event ID and closed result. Replace only the trailing `event.json` with each manifest filename in order, beginning with `part-00000.npz`. Reject unexpected paths, redirects or origin changes. Check sizes, NPZ arrays and pair totals. The list summary omits the part array. The manifest contains it.

**Check capacity** — `storage_status` returns bytes. The setter accepts whole MiB and event counts. To change just one instrument’s count, POST `{"config_entry_id":"ENTRY_ID","capture_limit":25}` to `/api/services/sigcap/set_storage_limits?return_response`. The response includes all three effective settings. Changing `global_limit_mib` from any entry affects every device. Keep retention changes separate from collection.

## Recover without duplicating work

- Subscribe to HA event type `sigcap_capture` before arming or poll status. Treat `state: finished` as a prompt to collect. Deduplicate by HA instance, MAC, entry ID and event ID. Separate downloaded, validated and accepted-for-analysis outcomes.
- On process restart, reconcile the newest rows first. The client lists ten by default. Direct REST can request up to 100, with no pagination in 0.3.0. Use the REST limit for busy sites. Poll frequently enough to avoid overflow and eviction. If the last known ID has disappeared, report a possible gap and check authorised archive copies. An overfull list cannot prove uninterrupted coverage.
- `last_capture` is transient and can describe an evicted file. Skip `recording` rows. Preserve `limited` and `interrupted` separately. A closed event can expire mid-download. Re-list after 404, keep partial files outside the analysis queue and use a new destination for retries.
- Require a zero exit code and parse stdout as JSON. The client generally emits JSON errors on stderr with exit 1. Argument and environment validation can produce plain usage text with exit 2. Never parse stale stdout after failure. Retry transient reads with bounded backoff. Escalate authentication, permission and persistent storage errors.
- A Core restart or integration reload loses the in-memory arm state. Wait for the expected entries, check the startup automation and compare the effective `config` before deciding whether to rearm. Check `full_lead` again for the first new event.
