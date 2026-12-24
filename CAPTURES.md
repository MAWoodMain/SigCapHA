# Automatic SigCap waveform recording

Arm the recorder **before** the event. While armed, it continuously receives raw current and voltage pairs from one instrument. It keeps recent frames in memory and saves an event when its start rule matches. The stream stays open for the next event. Home Assistant stores status changes in its state machine. Raw samples go to files.

## Set up a device

1. Install SigCapHA 0.3.0 and restart Home Assistant. Use SigCapFW 0.7.3 or later for improved stream recovery and diagnostics. Choose the correct instrument by its full MAC. A private LAN and stable Wi-Fi are important because the device HTTP connection is unauthenticated.
2. In **Settings → Devices & services → SigCap**, open the instrument’s options. Set its **capture IPv4 address** to its private LAN IP without a port. Reserve the address in DHCP if possible. Leaving it blank keeps capture disabled. The integration checks the device model and MAC before each stream. The address must be reachable from the HA server.
3. Stop any other waveform client for this instrument. Confirm adequate free disk space and check calibration. Nominal scaling is usable for bench testing. Verify thresholds on the actual installation.
4. Open **Developer tools → Actions → SigCap → Arm automatic capture** or add that action to an automation. Select the instrument, then choose a start source and end source independently. Each can use a SigCap measurement, a Home Assistant entity or an explicit action call. The same actions are available to authenticated API clients.
5. Check the **Capture state** sensor on the device. Wait for `armed` to get full prehistory. A trigger during `priming` still saves the available samples with `full_lead: false`. This flag describes coverage relative to the trigger. A delayed external condition can occur more than a buffer length after the physical onset.

### Heating example

The following HA automation arms on startup. Replace the entry ID with the one returned by `sigcap.capture_status` or choose the instrument in the editor. Run the action once now to avoid waiting for a restart. Arming lives in memory. Changing the device address or reporting interval or reloading an entry disarms it, so re-run the action afterwards.

```yaml
alias: Record heating cycles
triggers:
  - trigger: homeassistant
    event: start
actions:
  - action: sigcap.arm_capture
    data:
      config_entry_id: "REPLACE_WITH_ENTRY_ID"
      rate: 20000
      pre_seconds: 60
      start_source: power
      start_operator: above
      start_value: 11.4
      start_hold: 0.4
      end_source: power
      end_operator: below
      end_value: 9.4
      end_hold: 60
      post_seconds: 5
      max_seconds: 7200
mode: single
```

These values assume about 7.4 W standby. The start rule catches a small initial step, and the end rule includes pump overrun. Check the measured baseline before using the example. The UDP reporting interval does not affect waveform triggers.

### Mixed sources

Use this action to start when a climate device reports heating and finish after the SigCap has measured less than 9.4 W for a minute. The same syntax accepts an entity as the end source, for example `end_entity: sensor.pipe_temperature`, `end_operator: above` and `end_value: 55` with `end_source: entity`.

```yaml
action: sigcap.arm_capture
data:
  config_entry_id: "REPLACE_WITH_ENTRY_ID"
  start_source: entity
  start_entity: climate.living_room
  start_attribute: hvac_action
  start_operator: equals
  start_value: "heating"
  end_source: power
  end_operator: below
  end_value: 9.4
  end_hold: 60
```

For complex combinations, use a Home Assistant template binary sensor and compare its state to `"on"` or `"off"`. Alternatively choose `manual` on either side and call the matching action from an automation. An example with both sides manual needs only `config_entry_id`, `start_source: manual` and `end_source: manual` to arm. The pre-trigger buffer keeps filling while it waits.

## Rules and timing

Each condition has a `start_` or `end_` prefix. Unused fields should be omitted.

| Field | Values and meaning |
|---|---|
| `source` | Required. `power` in W, `current` in RMS A, `voltage` in RMS V, `entity`, or `manual`. Direct measurements use each 40 ms raw frame. |
| `entity`, `attribute` | Supply an entity ID only for the entity source. An optional attribute replaces the main state. Missing, unknown, unavailable and non-numeric values cannot satisfy numerical comparisons. |
| `operator`, `value` | Required except for manual. `above` and `below` are strict comparisons against a finite number in the source unit. `equals` and `not_equals` compare exact text for entities. Quote strings in YAML. |
| `hold` | Consecutive matching sample time, default 0 s. Up to 120 s for start and 3,600 s for end. One matching frame suffices at zero. A false or missing reading resets the hold. |
| `rate` | Pairs per second, one of 20000 (default), 40000 or 80000. Applies to the whole stream. |
| `pre_seconds` | 0–120, default 60. Counts back from the first qualifying frame, including when the start hold is long. |
| `post_seconds` | 0–600, default 0. Once the end hold is satisfied, record this additional fixed tail. |
| `max_seconds` | 1–14,400, default 3,600. Hard cap from onset, including start hold and tail. A cap ends the event as `limited`. |

Thresholds use levels. An already active load can trigger immediately. After an event, `waiting_clear` prevents repeated capture while the start rule remains true. A false start reading releases this latch. End checking begins on the next frame after confirmation. Durations round up to whole frames. Entity state is sampled when each frame arrives. Very short pulses between frames may be missed. Use a manual action from a HA trigger for pulses. During network catch-up, entity history and device samples can be offset.

## Storage limits and automatic cleanup

**Download anything you need to keep before upgrading or reducing a limit.** Starting with 0.3.0, the recorder can permanently delete older captures, including compatible recordings made with 0.2.0. Saving a limit does not delete anything immediately.

Open **Settings → Devices & services → SigCap** and select the instrument’s **Configure** button. The first limit is shared. Changing it on any instrument changes it for all of them. The other two settings follow the selected instrument’s MAC across restarts.

| Setting | Default | What it covers |
|---|---:|---|
| All devices – storage limit | 8,192 MiB (8 GiB) | The entire SigCap capture directory, including offline instruments |
| This device – storage limit | 4,096 MiB (4 GiB) | Files for this instrument |
| This device – maximum recordings | 100 | Whole events for this instrument, including a recording in progress |

Storage limits accept whole MiB from 1 to 1,048,576. Counts range from 1 to 10,000. A multi-part recording counts once. File sizes include manifests and unexpected regular files inside the archive. Backups and exported copies outside that directory are separate.

On each write, including the first pre-trigger block and subsequent parts, the recorder checks the writing device’s limits, the shared budget and a 2 GiB free-space reserve. It selects the oldest closed events on that device first to satisfy its own limits. If shared space is still short, it takes the oldest remaining events across all devices. Age comes from the recorded start time. Cleanup removes whole events and logs removals at INFO level.

Only closed events marked `complete`, `limited` or `interrupted` with a matching manifest and part inventory qualify. Active recordings, stale `recording` entries, unknown files and folders with extra files are protected. If even deleting every eligible event would leave too little room, the recorder stops in `error` without starting cleanup. It marks previously saved parts of the current event interrupted when possible. Check the limits, move protected data out of the archive if appropriate, then rearm.

Use **Developer tools → Actions → SigCap → Get capture storage usage** to inspect usage. **Set capture storage limits** changes one or more limits while recording stays armed. For example, to retain at most 25 events on one device while leaving both size limits unchanged, run

```yaml
action: sigcap.set_storage_limits
data:
  config_entry_id: REPLACE_WITH_ENTRY_ID
  capture_limit: 25
```

For scripts, edit [the storage example](examples/storage.json) and remove fields you want to leave unchanged. Check current usage first.

```text
python examples/capture.py storage_status --entry ENTRY_ID
python examples/capture.py set_storage_limits --entry ENTRY_ID --rules examples/storage.json
```

Download important events promptly. A later write can remove a closed event even if it appears in `last_capture` or a download is in progress. Refresh `list_captures` to see which files remain available.

## Actions for agents

All eight actions are under `sigcap`. Use an administrator account for API calls. An HA automation can also invoke actions internally. Keep bearer credentials private. Use the trusted, verified HTTPS origin of Home Assistant. Never send a Home Assistant token to the instrument.

| Action | Inputs and response |
|---|---|
| `capture_status` | No arguments returns `devices` with MACs, entry IDs and live status. Provide `config_entry_id` for one status object. |
| `storage_status` | Entry ID. Returns `global_used_bytes`, `global_limit_bytes`, `device_used_bytes`, `device_limit_bytes`, `device_captures`, `capture_limit`, `free_bytes` and `reserve_bytes`. |
| `set_storage_limits` | Entry ID and at least one of `global_limit_mib`, `device_limit_mib` or `capture_limit`. Returns all three settings. They also appear in `capture_status` under `storage_limits`. |
| `arm_capture` | Entry ID and rules above. The same configuration is idempotent. Disarm before changing rules. `connecting` acknowledges the request. Check readiness separately. |
| `start_capture` | Entry ID. Override the start rule on the next processed frame while priming, armed or waiting for the previous start condition to clear. |
| `stop_capture` | Entry ID. Finish a recording or tail on the next frame and remain armed. |
| `disarm_capture` | Entry ID. Close the stream. Any current event is marked interrupted. To preserve a normal ending, stop first and wait for completion. |
| `list_captures` | Entry ID and optional `limit` from 1 to 100, default 10. Returns `captures`, newest first, including unfinished events. |

POST JSON to `/api/services/sigcap/<action>?return_response`. Read the `service_response` field. The three query actions require responses. For YAML automations use `response_variable` with them. Control actions also work without asking for a response. A control call can return `pending` before the next sample arrives. Verify the resulting state before issuing another command.

The `sigcap_capture` event includes `config_entry_id`, `mac`, `state` and `event_id` where available. Subscribe before arming or poll status. Match both the entry and event ID. A `finished` event includes `result`, `reason`, `pairs`, `full_lead`, `utc_uncertain` and `manifest_url`. Use the event or `last_capture` for completion because the state sensor may already have returned to `armed`. Use `list_captures` to recover after a client restart.

### Windows or Linux client

The bundled Python 3.10+ example uses the standard library. Provide `HA_URL` and `HA_TOKEN` in the environment through a secret store. The client accepts verified HTTPS and loopback HTTP. Use `py -3` on Windows if needed. Replace the example identifiers. Run the discovery and arming commands before an event.

```text
python examples/capture.py capture_status
python examples/capture.py arm_capture --entry ENTRY_ID --rules examples/heating.json
python examples/capture.py capture_status --entry ENTRY_ID
```

After a trigger, retrieve the latest results and download the desired event. Disarm only when no more captures are wanted.

```text
python examples/capture.py list_captures --entry ENTRY_ID
python examples/capture.py download --entry ENTRY_ID --event EVENT_ID --out captures
python examples/capture.py disarm_capture --entry ENTRY_ID
```

Downloads go into a new event directory. The client checks part sizes and pair totals and writes the local manifest last. Inspect failures before retrying into a fresh directory. To use the HTTP API directly, GET the relative `manifest_url` from the same authenticated HA origin. Replace the final `event.json` path component with each numbered filename in `parts`. Files are served only while the config entry is loaded.

## Data integrity and capacity

- Recordings live in `<HA config>/sigcap_captures/<MAC>/<event_id>/`. A JSON manifest indexes lossless [SigCapCLI](https://github.com/MAWoodMain/SigCapCLI) NPZ files. The first part saves prehistory and start confirmation. Later parts hold up to 30 s. Inspect any part with `sigcap analyze part-00000.npz --json`. Raw codes, timing and scaling are preserved. Stream header CRC does not cover individual payloads.
- Treat a capture as a full cycle only after checking `result: complete`, `full_lead: true`, `calibrated`, and the trace itself. `start`, `onset` and `end` are Unix seconds anchored to the first frame receipt minus its duration. `end` is exclusive. `trigger_seq` identifies the confirming frame. Delayed continuous samples are retained. A delay or host clock shift over two seconds flags `utc_uncertain`. Align external events independently.
- A device drop, malformed frame or disconnect interrupts the event and clears history. Failed connections retry at 15, 30, 60, 120, 240 and then 300 seconds. Three consecutive memory allocation errors or a storage failure stop the recorder in `error`. Inspect status and device logs before rearming. A crash can leave an unfinished `recording` manifest. Never stitch across gaps.
- Allow about 4.8 MB/min at 20 kHz, 9.6 at 40 kHz and 19.2 at 80 kHz, plus file overhead. The network carries raw data even in standby. Memory depends on prehistory plus start hold. At 80 kHz with both at 120 s, raw history alone can use 76.8 MB, with additional temporary copies during writes. Start at 20 kHz.
- Allow space for the longest expected event within both [storage limits](#storage-limits-and-automatic-cleanup). A five-second queue separates reading from disk writes. Slow storage or weak Wi-Fi can still interrupt acquisition.
