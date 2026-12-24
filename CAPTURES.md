# Automatic SigCap waveform recording

Arm the recorder **before** the event. While armed, it continuously receives raw current and voltage pairs from one instrument. It keeps recent frames in memory and saves an event when its start rule matches. The stream stays open for the next event. Home Assistant stores status changes in its state machine. Raw samples go to files.

## First capture in five minutes

Use this test on an idle, commissioned instrument. It records whatever is already happening. No change to the appliance or thermostat is required. **A test write can evict old captures.** Check usage and export irreplaceable events first. If another operator has armed the recorder, leave it running and agree on a test window.

### Prepare Home Assistant

1. On Home Assistant 2026.10 or later, open **Settings → Marketplace**. Add `https://github.com/MAWoodMain/SigCapHA` as a custom integration repository. Install **SigCap** and restart Home Assistant Core. For manual installation or older HACS menus see [installation](README.md#install).
2. Use SigCapFW 0.7.3 or later for stream recovery and diagnostics. Enable **UDP Telemetry** on a trusted LAN if you want the electrical sensors. Under **Settings → Devices & services**, accept discovery or add **SigCap** using its Wi-Fi MAC. Check the integration page shows version **0.4.0**. Match the full MAC against the instrument before recording.
   To use [network firmware updates](FIRMWARE.md), migrate once over USB to 0.8.1 or newer. Finish recording and disarm before an update. No pre-trigger samples are buffered during maintenance.
3. Open **Settings → Devices & services → SigCap → Configure** on that entry. Enter the instrument’s private LAN IPv4 address, for example `192.168.1.42`, without a scheme or port. Reserve it in DHCP. A blank address leaves waveform capture disabled. The HA server needs direct access to the device's unauthenticated HTTP service. HA checks its model and MAC before streaming.
4. Open **Settings → Tools → Actions** (called **Developer tools → Actions** on some versions). Search for `sigcap.capture_status`, leave the instrument blank and press **Perform action**. Find your MAC under `devices`. Copy its `config_entry_id`, distinct from the MAC, entity ID and HA device ID. Expect `configured: true`, `state: disarmed` and no active event. Run **Get capture storage usage** for that entry. Check the [limits](#storage-limits-and-automatic-cleanup) and available space. Close other waveform clients for this instrument.

### Record and retrieve a short test

Use **Actions** for each step and select the same instrument every time. For step 1, you can switch to YAML mode and replace the entry ID in this block. The visual editor accepts the same settings.

```yaml
action: sigcap.arm_capture
data:
  config_entry_id: "REPLACE_WITH_ENTRY_ID"
  start_source: manual
  end_source: manual
  rate: 20000
  pre_seconds: 5
  max_seconds: 60
```

1. Perform **Arm automatic capture** once. Open **Get capture status** and poll until `state: armed` and `buffer_seconds: 5`. A successful arm request can initially return `connecting`. If it stays there or enters `retrying`, see [recovery](#troubleshooting).
2. Perform **Start capture now**. Confirm `recording` and note `event_id`. Wait several seconds, then perform **Finish capture now** before the 60-second limit. **Disarm capture** during recording would mark it interrupted.
3. Run **List captures**. Match the event ID. Expect `result: complete`, `reason: manual`, `full_lead: true`, `lead_seconds: 5` and a positive `pairs` count. At 20 kHz, five seconds of prehistory alone contribute 100,000 pairs. If you missed the deadline, expect `limited`. Check for that result before issuing another stop.
4. For this test, **Disarm capture** after the event closes. Confirm `disarmed`. For regular monitoring the recorder can stay armed between events.
5. **Collect the files.** On a computer with a verified HTTPS connection to HA, use the [download steps](#download-a-closed-event). If you only have the HA interface and authorised access to the HA configuration share, copy the whole closed folder from `<HA config>/sigcap_captures/<12-digit MAC>/<event_id>/` to a new local directory. Use the uppercase MAC without separators. Keep `event.json` and every numbered NPZ together. The action response contains metadata and a relative URL. It does not transfer the samples.
6. Run [the offline integrity check](ANALYSIS.md#check-and-reconstruct-an-event) and compare the pair count with HA. A manual test proves the path to disk. Verify an actual cycle and its leading edge before relying on automatic detection.

For an automated walkthrough and sample responses see the [agent runbook](AGENT-API.md). To monitor heating, disarm the manual test first, then use the rules below. **Wait for the buffer to fill while the appliance is idle.** If the trigger fires during `priming`, the recorder saves the samples it already has. Even `full_lead: true` only guarantees the requested time before the trigger. A late thermostat report can still miss the physical start.

## Automatic rules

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

These values assume about 7.4 W standby. This example aims to catch a small initial step and retain the subsequent pump overrun while power remains elevated. Check the measured baseline before using the example. The UDP reporting interval does not affect waveform triggers.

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

Prefix condition fields with `start_` or `end_`. The rate and three duration fields ending in `_seconds` are global to the rule. Omit unused fields. A manual side takes no operator, value, entity, attribute or nonzero hold. Set `max_seconds` strictly greater than `start_hold`.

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

Use **Settings → Tools → Actions → SigCap → Get capture storage usage** to inspect usage. **Set capture storage limits** changes one or more limits while recording stays armed. For example, to retain at most 25 events on one device while leaving both size limits unchanged, run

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

See the [agent runbook](AGENT-API.md) for the state diagram, request and response examples, and recovery after missed events.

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

## Connect a Windows or Linux client

On the client computer, download the [repository ZIP](https://github.com/MAWoodMain/SigCapHA/archive/refs/heads/main.zip) and extract it. Open a terminal in the folder containing `examples`. The control and download client requires Python 3.10+ and uses only the standard library. Installing the HA integration alone does not put these files on your laptop.

### Choose the right address

| Connection | Address and credentials |
|---|---|
| HA server to SigCap | Private device IPv4 in **Configure**. Only HA opens this waveform stream. |
| Laptop or agent to HA | Set `HA_URL` to the verified HTTPS origin of HA, including the port if needed. Omit dashboard paths, `/api`, query strings and credentials. The client connects directly and rejects redirects. |
| Local testing | HTTP is accepted only at `localhost`, `127.0.0.1` or `[::1]` when HA or an authorised local endpoint really runs there. On a laptop, localhost means that laptop. |

If the browser only works at `http://homeassistant.local:8123` or a LAN IP over HTTP, start with the UI and configuration-share route above. For remote scripting, obtain the working [secure HA endpoint](https://www.home-assistant.io/docs/configuration/remote/) from your administrator. Verify the hostname and certificate in the browser, then use that exact origin. Changing the scheme alone cannot enable TLS. Resolve certificate trust or DNS errors on the client before continuing. Keep certificate verification enabled.

On a verified HA connection, open the administrator’s **Profile → Security → Long-lived access tokens** and create a named token for this client. See [HA authentication](https://developers.home-assistant.io/docs/auth_api/). A browser login does not authenticate Python. Keep the admin token out of command arguments, files, transcripts and agent prompts. For unattended use inject it from a secret store into the worker process. Revoke unused tokens. Never send one to SigCap.

**Windows PowerShell** — use a private session. This prompts without echoing the token. The child process receives it as a plain environment variable.

```powershell
$env:HA_URL = Read-Host "Verified HA HTTPS origin"
$secret = Read-Host "HA admin token" -AsSecureString
$env:HA_TOKEN = [System.Net.NetworkCredential]::new("", $secret).Password
Remove-Variable secret
py -3 examples/capture.py capture_status
```

**Linux Bash**

```bash
read -r -p 'Verified HA HTTPS origin: ' HA_URL
read -r -s -p 'HA admin token: ' HA_TOKEN
printf '\n'
export HA_URL HA_TOKEN
python3 examples/capture.py capture_status
```

Expect JSON with `devices`. Choose the matching MAC and copy its `config_entry_id`. Substitute this for `ENTRY_ID` below. Use `py -3` on Windows or `python3` on Linux wherever the examples use `python`. Run commands in the same session. When finished use `Remove-Item Env:HA_TOKEN` in PowerShell or `unset HA_TOKEN` in Bash before running offline analysis or unrelated programs.

### Download a closed event

```text
python examples/capture.py list_captures --entry ENTRY_ID
python examples/capture.py download --entry ENTRY_ID --event EVENT_ID --out captures
```

Use the 32-character lowercase hexadecimal `event_id` from the desired row. Wait for `complete`, `limited` or `interrupted`. The last two give partial evidence. The client creates `captures/EVENT_ID/`, checks file lengths and manifest pair totals, then writes `event.json` last. It refuses to overwrite a directory. Retain failed downloads separately and retry with a fresh `--out` parent. [Validate the NPZ contents](ANALYSIS.md) before accepting the download.

For a production rule, first adapt [heating.json](examples/heating.json) to measured standby and load levels. The JSON omits the entry ID. Check that the manual test is disarmed and that the device is idle.

```text
python examples/capture.py arm_capture --entry ENTRY_ID --rules examples/heating.json
python examples/capture.py capture_status --entry ENTRY_ID
```

Leave the recorder armed for subsequent events. HA owns the stream so the laptop can disconnect. For reliable startup after a Core restart, use the HA automation above. To end monitoring, wait for the current event to finish before running `python examples/capture.py disarm_capture --entry ENTRY_ID`.

## Troubleshooting

Run **Get capture status** first. Save the entry ID, state, time, `error`, `interruptions`, firmware version and event ID. For server errors, inspect **Settings → System → Logs** for SigCap. Redact credentials and private network details before sharing logs.

| Symptom | What to check and how to recover |
|---|---|
| Missing actions or options | Confirm version 0.4.0, restart Core after installation and refresh the UI. Wait for the entry to load. Use an administrator account. |
| `configured: false` or identity mismatch | Check the Wi-Fi MAC against the device, its DHCP lease and the capture IPv4 field. Correct the entry before arming. A working UDP sensor alone does not prove HTTP reachability. |
| `SigCap HTTP 409` or ADC busy | Find the current waveform owner, including another HA instance, CLI or browser. Agree on a handover and close that stream. Allow HA to retry. |
| Wi-Fi loss, `ESP_ERR_TIMEOUT`, sequence break or dropped samples | Inspect signal, AP restarts, network reachability from HA, device uptime and drops. Check storage latency. Use 20 kHz for a controlled retest. The recorder interrupts the event and retries. Wait for a new full buffer and an idle interval. Keep fragments separate. |
| Repeated `ESP_ERR_NO_MEM` | After three consecutive allocation failures HA stops. Save HA logs, device reset reason if available, free and largest internal memory, task count and stream-drop readings before restarting anything. Check firmware and competing clients. Resume only after the cause is addressed. Escalate repeated failures with the logs. |
| Trigger never fires or stays in `waiting_clear` | Check units, calibration and strict above/below thresholds. Inspect the actual entity state and attribute under **Tools → States**. Missing readings break a hold and cannot release the latch. Wait for a valid false start condition. |
| Missing leading edge | Check `full_lead`, `lead_seconds`, startup time and recent reconnects. Arm sooner, lengthen prehistory or choose an earlier direct power threshold. A delayed entity report may exceed even 120 seconds. Lost samples cannot be recovered. |
| Unexpected short recording | Inspect `result` and `reason`. A manual stop bypasses the tail. A duration cap produces `limited`. Check rules, time cap and disk budget before rearming. |
| Storage error or stale `recording` | Get storage usage. Check global and device caps, free space, permissions and the largest expected event. Compare the ID with live status. After confirming no writer owns it, preserve a stale folder outside the HA archive for review. Do not relabel it complete. Fix space or access and explicitly rearm. |
| Client rejects URL or certificate | Confirm the verified HA hostname, port, certificate chain, client clock and Python trust store. Use the [connection steps](#choose-the-right-address). |
| 400, 401 or 403 from HA | Check fields and `?return_response` for 400. For 401 check token validity and origin. For 403 check administrator privileges. Avoid repeatedly submitting failed requests. |
| 404 during download | Refresh status and list captures. Verify the entry is loaded, the event is retained and the filename is in the manifest. Look for an exported copy if cleanup has already run. |

## Data integrity and capacity

- Recordings live in `<HA config>/sigcap_captures/<MAC>/<event_id>/`. A JSON manifest indexes lossless [SigCapCLI](https://github.com/MAWoodMain/SigCapCLI) NPZ files. The first part saves prehistory and start confirmation. Later parts hold up to 30 s. Inspect any part with `sigcap analyze part-00000.npz --json`. Raw codes, timing and scaling are preserved. Stream header CRC does not cover individual payloads.
- Treat a capture as a full cycle only after checking `result: complete`, `full_lead: true`, `calibrated`, and the trace itself. `start`, `onset` and `end` are Unix seconds anchored to the first frame receipt minus its duration. `end` is exclusive. `trigger_seq` identifies the confirming frame. Delayed continuous samples are retained. A delay or host clock shift over two seconds flags `utc_uncertain`. Align external events independently.
- A device drop, malformed frame or disconnect interrupts the event and clears history. Failed connections retry at 15, 30, 60, 120, 240 and then 300 seconds. Three consecutive memory allocation errors or a storage failure stop the recorder in `error`. Inspect status and device logs before rearming. A crash can leave an unfinished `recording` manifest. Never stitch across gaps.
- Allow about 4.8 MB/min at 20 kHz, 9.6 at 40 kHz and 19.2 at 80 kHz, plus file overhead. The network carries raw data even in standby. Memory depends on prehistory plus start hold. At 80 kHz with both at 120 s, raw history alone can use 76.8 MB, with additional temporary copies during writes. Start at 20 kHz.
- Allow space for the longest expected event within both [storage limits](#storage-limits-and-automatic-cleanup). A five-second queue separates reading from disk writes. Slow storage or weak Wi-Fi can still interrupt acquisition.
