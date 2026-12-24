# Reading a SigCapHA recording

Use a local copy of a **single closed event**. Follow [the download steps](CAPTURES.md#download-a-closed-event) first. Keep the manifest and all the NPZ files. Work outside HA's managed archive so analysis files cannot interfere with retention. Examples assume the extracted repository as the current directory. Replace `EVENT_ID` with the selected folder name.

## Check and reconstruct an event

The [offline checker](examples/inspect_capture.py) needs Python 3.10+ and NumPy. It runs independently of HA, an API token or a live instrument. In a local analysis environment use `py -3` on Windows or `python3` on Linux in place of `python` if needed.

```text
python -m pip install numpy
python examples/inspect_capture.py captures/EVENT_ID
python examples/inspect_capture.py captures/EVENT_ID --raw EVENT_ID.iv.bin
```

The first inspection needs no additional disk space for a joined file. The optional second pass creates a new binary file with four bytes per pair. Use a fresh name outside the source directory. Process one event at a time. The script reads one part at a time and checks names, file sizes, array lengths and types, rate, reported gaps, common header, sample totals, part times and exclusive end time. An error may leave a partial output. Accept results only on exit 0 and matching JSON. For example, an eight-second manual recording might return

```json
{"event_id":"0123456789abcdef0123456789abcdef","result":"complete","pairs":160000,"rate":20000,"duration_s":8.0,"parts":2,"full_lead":true,"calibrated":true,"utc_uncertain":false}
```

The binary file contains unsigned little-endian 16-bit codes in the order I0, V0, I1, V1 and so on, without headers or separators. It is a convenience copy. Keep the original files for scaling, time and provenance. The following reads a small window around the trigger without loading the whole joined file.

```python
import json
from pathlib import Path
import numpy as np

event_id = "EVENT_ID"
folder = Path("captures") / event_id
event = json.loads((folder / "event.json").read_text(encoding="utf-8"))
iv = np.memmap(event_id + ".iv.bin", mode="r", dtype="<u2").reshape(-1, 2)
assert len(iv) == event["pairs"]
rate = event["rate"]
onset_index = round((event["onset"] - event["start"]) * rate)
lo, hi = max(0, onset_index - rate), min(len(iv), onset_index + rate)
t_relative = (np.arange(lo, hi) - onset_index) / rate
i_codes, v_codes = iv[lo:hi].T
print(len(t_relative), int(i_codes[0]), int(v_codes[0]))
```

## Manifest and NPZ reference

| Field in `event.json` | Interpretation |
|---|---|
| `schema`, `mac`, `config_entry_id`, `event_id`, `config` | Schema 1, instrument and HA identity, unique recording and validated rule snapshot. |
| `start`, `onset`, `end` | Unix seconds for the first retained sample, first qualifying frame and exclusive end. The last retained sample is approximately `end - 1 / rate`. |
| `trigger`, `trigger_seq`, `trigger_received` | Trigger source, confirming frame sequence and HA host wall-clock receipt of that frame. The latter includes hold and delivery delays. |
| `lead_seconds`, `full_lead` | Actual time before onset and whether the configured buffer was available. A zero-second request can have full lead. |
| `rate`, `pairs`, `parts` | Pairs per second, total pairs and ordered files. Each part declares `file`, `start`, `pairs` and `size_bytes`. The first holds prehistory plus confirmation. Subsequent parts hold up to 30 seconds. |
| `result`, `reason` | `recording` is open. `complete` may mean a condition or manual stop. `limited` hit the time cap. `interrupted` includes stream failures, disarming and storage interruptions. |
| `calibrated`, `utc_uncertain`, `peak_delivery_lag_s`, `peak_clock_shift_s` | Scaling validity and timing quality. Peaks cover the current stream up to the write, potentially including earlier events. |

Each NPZ contains parallel one-dimensional `i_codes` and `v_codes` arrays and a scalar JSON string called `metadata_json`. Read it with `json.loads(pack["metadata_json"].item())` inside `with np.load(path, allow_pickle=False) as pack:`. It contains `start_time_s`, `sample_rate_hz`, effective oversampling `eff_osr`, gap information and a `header` with ADC ranges, zero codes, gains, polarity, calibration and I/V skew. A continuous header can have `sample_count: 0`. Use the arrays and manifest to count pairs. The stream CRC covers the header only. `crc_verified: false` is expected for these files.

## Convert to engineering units

Install the [SigCapCLI SDK](https://github.com/MAWoodMain/SigCapCLI) in your analysis environment with Git and `python -m pip install "git+https://github.com/MAWoodMain/SigCapCLI.git"`. For one part run `sigcap analyze captures/EVENT_ID/part-00000.npz --json`. For the entire recording use the SDK's stored range and calibration conversion. This example weights each pair equally across differently sized parts. Run it after the checker succeeds.

```python
import json
from pathlib import Path
import numpy as np
from sigcap import load_npz

folder = Path("captures") / "EVENT_ID"
event = json.loads((folder / "event.json").read_text(encoding="utf-8"))
sum_iv = sum_ii = sum_vv = 0.0
count = 0
for part in event["parts"]:
    data = load_npz(folder / part["file"])
    i = np.asarray(data.i_amps(), dtype=np.float64)
    v = np.asarray(data.v_volts(), dtype=np.float64)
    sum_iv += float(np.sum(i * v))
    sum_ii += float(np.sum(i * i))
    sum_vv += float(np.sum(v * v))
    count += len(i)
assert count == event["pairs"] and count > 0
print("calibrated" if event["calibrated"] else "nominal scaling only")
print("W", sum_iv / count, "A RMS", (sum_ii / count)**0.5,
      "V RMS", (sum_vv / count)**0.5)
```

These means include standby and tail. For a power timeline, compute mean instantaneous I × V over consecutive windows, carrying any unfinished window across the next part. At 20 kHz a 40 ms window contains 800 pairs. Keep nominal values labelled if calibration is false. Avoid treating apparent power (RMS volts × RMS amps) as active watts.

## Align the waveform with HA history

1. For zero-based sample index `k` across the whole recording, use `start + k / rate`. Derive part offsets from cumulative pair counts. At 20 kHz the spacing is 50 µs. Absolute UTC is estimated from the first frame’s arrival at HA minus 40 ms, then advanced by sample count. Even a clean stream may have initial network delay.
2. Check `utc_uncertain`. It is set if delivery lag or the host clock shift exceeds two seconds. Inspect both peaks, host time synchronisation and HA restarts. Do not shift individual parts to fit wall-clock receipt times.
3. In HA History, select the power meter, relevant pipe temperatures, thermostat and hot-water controller. Start several minutes before `start` and finish after `end`. Convert the HA display timezone to UTC. Record sample freshness and missing intervals. A first state may have been carried forward.
4. Compare multiple electrical transitions with an independent meter. Average the waveform over comparable reporting intervals. Note the spread of the offsets and preserve any correction separately. A thermostat call, electrical load and temperature rise can legitimately occur at different times.
5. Before classifying a full cycle, require a suitable end reason, sufficient prehistory, a visible idle baseline, intact parts and plausible timing. Flag nominal scaling, uncertain UTC and incomplete events independently. Never bridge separate events across a reconnect.
