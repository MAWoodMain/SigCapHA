# SigCap firmware in Home Assistant

SigCapHA 0.4.0 adds one **Firmware** update entity per paired instrument. Install the integration through Marketplace or HACS and restart Core first. The integration version and instrument firmware version are separate. Updating one never installs the other.

## Pair an instrument once

1. Finish any active recording, wait for it to close and disarm the recorder. Pause automations that would immediately rearm it. Save the rule settings if you plan to restore them.
2. Boards on 0.7.x or earlier have one application slot. Follow the [USB migration and backup instructions](https://github.com/MAWoodMain/SigCapFW/blob/main/docs/OTA.md) for REV A 0.8.1 or newer. Isolate the instrument from mains before using USB. Keep **Erase device** off. Use the separate flash parts to preserve calibration and Wi-Fi.
3. With Wi-Fi connected, open the USB serial console at 115200 baud. Turn off logging. Use `api status` to match the Wi-Fi MAC and private IPv4 address to the correct HA device. Reserve that address on the router. Run `api ota pair` and copy the 64 hexadecimal characters privately. Each pairing generates a replacement key.
4. Over a trusted connection to HA, open **Settings → Devices & services → SigCap** and choose the configuration cog on that instrument. Enter the IPv4 address without port or scheme and the **Firmware pairing key**. Submit. HA verifies the board's identity and saves the key in private HA storage. Protect HA backups and the USB console.
5. Open the SigCap device page. Its **Firmware** entity shows the installed and latest versions. No update is offered until a newer stable release exists. Without pairing there is no firmware entity or GitHub check. Existing telemetry and recording continue to work.

## Install and verify

Open **Settings → System → Updates** or select **Firmware** on the device. Review the release notes and the target instrument. Finish recordings, disarm and close any direct USB or network captures. Choose **Install**. Keep HA, Wi-Fi and instrument power available. Progress covers download, upload, reboot and confirmation. Monitoring pauses and volatile counters reset. HA refuses to install while capture is armed, and refuses new arming during installation.

After reboot, HA checks the instrument identity, slot, embedded version and application digest before confirming. Check that the installed version matches the target, the update is complete and readings have resumed. Restore capture rules deliberately and wait for pre-trigger history to refill. There is no automatic rearm.

HA checks the latest stable [SigCapFW release](https://github.com/MAWoodMain/SigCapFW/releases/latest) on setup and every four hours. A running capture uses the last verified version. To refresh when idle, run **Home Assistant: Update entity** on the firmware entity. Only HA needs outbound HTTPS to GitHub and its release asset hosts. The board uses local HTTP on port 80. The shared key authenticates commands and status. HTTP is unencrypted and other device APIs remain unauthenticated. Restrict access to a trusted LAN. The design trusts HA and GitHub releases.

## Automation and agent checks

1. Use an authorized HA account. Match the SigCap entry ID and MAC with `sigcap.capture_status`. Discover the **update** entity on that same device using HA's entity registry. Entity IDs can be renamed. Never send a pairing key to an action.
2. Save the rule configuration. Arrange a maintenance window with the recording owner. Require `state == "disarmed"`, `event_id == null` and `firmware_updating == false`. Refresh the entity with `homeassistant.update_entity`. Read its state and attributes. Require `on`, `device_class == "firmware"`, no installation in progress and an approved `latest_version`. Record the installed and target versions. Respect skipped updates.
3. Call HA's [standard install action](https://www.home-assistant.io/integrations/update/#action-updateinstall) once. For example, replace the example entity ID in Developer Tools → Actions.

   ```yaml
   action: update.install
   target:
     entity_id: update.sigcap_abcd_firmware
   ```

   REST clients can POST `{"entity_id":"update.sigcap_abcd_firmware"}` to `/api/services/update/install`. Use the same HA authentication as for capture. Omit version and backup. Only the current stable release is supported. HA checks the release again before transfer.
4. Observe `in_progress` and `update_percentage` via state events or GET `/api/states/<entity_id>` every few seconds. A request timeout leaves the outcome unknown. Never repeat a write based on timeout alone. Allow five minutes for transfer and reboot, then investigate unresolved status. Require state `off`, `in_progress == false` and `installed_version` equal to the recorded target. A skipped release can also show `off`. Verify telemetry before restoring any owned capture rules.

## Troubleshooting

| Symptom | Action |
|---|---|
| No entity or pairing refused | Check integration version, firmware layout, private address, MAC and Wi-Fi. Disarm and verify the most recent key. A blank key keeps an existing pairing. |
| Unavailable | Check HA access to GitHub, rate limits, board address, key and any external stream. Refresh after resolving. Local capture does not require GitHub. |
| Boot unconfirmed | A trial restarts after 150 seconds without confirmation and falls back to its previous image on reset. Let it reconnect, refresh and verify the version before retrying. Use USB recovery if it stays offline. |
| Key replaced or compromised | Run `api ota disable` via USB to revoke board access. Select **Forget the saved firmware key** in HA. Forgetting alone only clears HA's copy. Pair again with a fresh key if needed. |
