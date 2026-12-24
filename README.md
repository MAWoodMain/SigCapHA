# SigCap for Home Assistant

Read power, voltage, current and net energy from one or more [SigCap REV A](https://github.com/MAWoodMain/SigCapHW) instruments over the local network. Version 0.4.0 keeps [one-second UDP telemetry](https://github.com/MAWoodMain/SigCapFW/blob/main/docs/API.md#5-one-second-udp-telemetry) passive by default. Administrators can also arm an independent, continuous HTTP waveform stream and save events locally. Telemetry and recording run locally. Optional [firmware updates](FIRMWARE.md) use GitHub releases.

## Where to start

| Goal | Instructions |
|---|---|
| Update instrument firmware | [Pair over USB and install from Home Assistant](FIRMWARE.md) |
| Install and verify a short manual capture | [First capture in five minutes](CAPTURES.md#first-capture-in-five-minutes) |
| Arm a heating rule after HA restarts | [Automatic rules](CAPTURES.md#automatic-rules) |
| Collect files on Windows or Linux | [Connect a client](CAPTURES.md#connect-a-windows-or-linux-client) · [Download](CAPTURES.md#download-a-closed-event) |
| Integrate an agent or script | [Test sequence, state diagram, REST examples and recovery](AGENT-API.md) |
| Inspect samples and align timestamps | [NPZ format and analysis](ANALYSIS.md) · [Offline checker](examples/inspect_capture.py) |
| Recover after a failure | [Troubleshooting](CAPTURES.md#troubleshooting) |

## Automatic waveform captures

Choose separate conditions for the start and end of each event. For example, record when raw active power rises above 11.4 W for 0.4 s and finish after it stays below 9.4 W for a minute. Or start on a thermostat attribute and finish on a pipe temperature. The recorder keeps up to two minutes of pre-trigger waveform history, even when a Home Assistant trigger arrives late.

**Upgrading from a version before 0.3.0** enables [automatic cleanup](CAPTURES.md#storage-limits-and-automatic-cleanup) on capture writes. Defaults are 8 GiB across all devices and 4 GiB or 100 events per instrument, whichever fills first. Export important recordings before upgrading. You can change these limits in the integration options or through `sigcap.set_storage_limits` and check usage with `sigcap.storage_status`.

[Operator and agent guide](CAPTURES.md) · [Python client](examples/capture.py) · [Heating example](examples/heating.json)

## Install

1. In **Settings → Marketplace**, open the menu for custom repositories. Add `https://github.com/MAWoodMain/SigCapHA` as an **Integration**, then install **SigCap** and restart Home Assistant Core. In older Home Assistant installations with HACS, use **HACS → Custom repositories** and restart after downloading.
2. Enable **Settings → UDP Telemetry** in [SigCapSW](https://mawoodmain.github.io/SigCapSW/) or run `api telemetry on` on the USB console. Only use broadcasts on a trusted network. Packets are unencrypted and unauthenticated.
3. Confirm the discovered instrument under **Settings → Devices & services**. Alternatively, choose **Add integration → SigCap**. It listens for about two seconds and lists broadcasting instruments. Select one or enter its Wi-Fi MAC address. Repeat for each device.
4. Use the integration options to set the reporting interval to **1, 5, 10, 30 or 60 seconds**. Five seconds is the default. Choosing one second publishes every received measurement, including partial windows during mode changes.

For manual installation, copy `custom_components/sigcap` into the Home Assistant configuration directory under `custom_components/` and restart. Requires Home Assistant 2026.10 or newer. This is a custom repository, independent of Home Assistant Core.

## Measurements

| Entity | Meaning |
| --- | --- |
| Voltage and current | Total RMS in V and A, weighted by sample duration |
| Active power | Mean of simultaneous voltage × current, in W |
| Apparent power and power factor | RMS product in VA and signed power ratio in percent |
| Frequency | Voltage crossings in Hz. Unavailable if the device reports no reliable frequency |
| Net energy | Signed device counter in kWh, with a reset timestamp for Home Assistant statistics |

The integration processes every received window. It weights partial windows by their duration, combines squared RMS values and derives power factor from the resulting statistics. It takes net energy directly from the firmware's cumulative counter. A missed packet can affect the displayed averages while the next counter value still includes energy measured during that gap.

Net energy can decrease with exported power. It uses the Home Assistant `total` state class. A firmware restart clears the device counter. SigCap infers a restart from sequence and uptime, so energy after the last received packet before a reboot cannot be reconstructed. Periods the firmware could not measure are excluded. This version does not separate imported and exported energy.

## Diagnostics and networking

- The integration identifies devices by MAC address, independent of DHCP changes for UDP. The optional capture address must still match the instrument after an IP change. One IPv4 listener handles all devices. It releases UDP port **49321** when the last entry is unloaded.
- Wi-Fi signal, missed packets, calibration, streaming and measurement validity are diagnostic entities. Uptime, sample rate, skipped and dropped sample counts are disabled by default. Missed packets count sequence gaps since setup or the last detected restart. Sample counts cover the reporting window.
- No fresh packet for **10 seconds** makes a device unavailable. It recovers on the next fresh packet. An invalid window immediately marks electrical readings unavailable. The device's net counter and diagnostics remain available.
- mDNS discovery uses `_sigcap._tcp.local.`. Discovery can succeed even when telemetry is switched off. If no readings arrive, check firmware, UDP settings, AP isolation and the host firewall. Home Assistant must receive local IPv4 broadcasts. Manual MAC entry does not route packets across VLANs. Container installations may need host networking.
- SigCap continues broadcasting during streaming. Use only one waveform client at a time. Disarm the HA recorder before opening a waveform stream in SigCapSW or SigCapCLI.

## Development

With Python 3.14 in a virtual environment, install `requirements-test.txt` and run `python -m pytest -q`. Run `ruff check custom_components tests examples` as well. Tests use simulated devices and need no hardware.
