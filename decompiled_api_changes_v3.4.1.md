# Seestar app v3.4.1: API changes and what seestarpy could add

- **Source**: `D:\tmp\Seestar_v3.4.1.apk`, versionName `3.4.1`, versionCode `152`,
  package `com.zwo.seestar`. Decompiled 2026-10-25 with androguard 4.1.4 (DAD
  decompiler plus Gson `@SerializedName` annotations, so the JSON keys below
  are the real wire names).
- **Baseline**: app v3.3.0-Beta1 (`E:\WHOPA\Seestar_v3.3.0b\`, see
  `decompiled_api_commands_v3.3.0.txt`).
- **Extract**: `E:\WHOPA\Seestar_v3.4.1\` (dex files, plus the bundled 64-bit
  firmware tarball unpacked to `firmware_64\`).
- **Status**: everything here is from static analysis. **Nothing has been
  tested on a scope yet.**

## Summary

| | v3.3.0b | v3.4.1 |
|---|---|---|
| `CmdMethod` enum (RPC methods) | 79 | **108** (+29, none removed) |
| New OTA enum (`OtaCmdMethod`) | — | 6 methods |
| Firmware bundled in APK | Alpaca 1.2.0-3 | Alpaca 1.3.1-1, plus 18 new method strings in `zwoair_imager` |

seestarpy already calls 4 of the 29 new methods (`scope_speed_move`,
`scope_sync`, `set_view_plan`, `stop_batch_stack`). Of all 108 app methods,
72 have no seestarpy wrapper.

---

## P0: possible bug in the existing code

### `raw.scope_speed_move` sends the wrong parameter names

seestarpy sends `{"speed", "angle", "dur_sec"}`. Both the v3.4.1 app
(`ScopeSpeedMoveParams`) **and ZWO's own Alpaca bridge in the firmware**
(`SeestarCtrl.dll`) send:

```json
{"method":"scope_speed_move","params":{"percent":P,"angle":A,"level":L,"dur_sec":D}}
```

The app's `moveScope(angle: Double, percent: Int, level: Int)` uses
`dur_sec` = 3 by default. `speed` doesn't appear in v3.4.1 at all. **Test this
live**, because the firmware may still accept `speed` as a legacy alias.

### Checked and correct

- `scope_sync` → `[ra_deg/15, dec_deg]` (hours, degrees). This matches seestarpy.

---

## P1: new commands worth wrapping

Parameter names are the JSON keys. In the third column, "fw-old" means the
firmware bundled with v3.3.0b already had the method (only the app UI is new),
and "fw-new" means the method first appears in this firmware.

### Calibration: dark library (fits the calibration-architecture work)

| Method | Params | Firmware | Notes |
|---|---|---|---|
| `get_dark_files` | `{"name": str}` | fw-new | Returns `{path, list_type, list:[{group_name, files:[{name, thn, count, type, date, temperature, expired, exposure_sec}]}]}`. Gives the full dark library inventory, including temperature and expiry. |
| `start_create_calib_frame` | `{"type": str, "wide_cam": bool, "customer_library": bool}` | fw-old | Progress appears in app-state `CreateCalibFrame` (`state, lapse_ms, code, error, type`). Valid `type` values are still unknown. |
| setting `enable_dark_library` | `set_setting` | fw-new | Turns on library-based dark subtraction. View-state `DarkLibrary`. |

### Stacking and post-processing

| Method | Params | Firmware | Notes |
|---|---|---|---|
| `start_planet_stack` / `stop_planet_stack` | `{"file": str, "mode": str}` / none | fw-old | On-scope planetary stacking from a video. App-state `PlanetStack` (`state, percent, lapse_ms, input_thn, output_file, route, code`). |
| `set_batch_stack_setting` (extended) | adds `batch_startrails_mode` (0=MAX, 1=DECAY, 2=BOTH), `key_frame` | — | Star-trail batch modes. App-state `BatchStack` now carries `estimated_sec, remaining_sec, task_type, output_file`. |
| `get_albums` filter | `stacked`, `video_stack`, `stack`, `startrail`, `comet` | — | New album filter values. |
| stack settings | `startrail_mode`, `startrails_duration_min`, `save_meteor_frame` | fw-new | `save_meteor_frame` and `save_fit_header` are new in the firmware. |

### File operations over JSON-RPC (these replace SMB)

| Method | Params | Firmware | Notes |
|---|---|---|---|
| `delete_image` | `{"name": [str, ...]}` | fw-old | Batch delete. A sibling of `remove_file`. |
| `fits_to_jpg` | `{"name": str}` | fw-old | Returns `{jpg_name}`. Converts FITS to JPEG on the scope, which is handy for thumbnails and the dashboard. |

### Photometry and WCS (high value for CrowdSky)

| Method | Params | Firmware | Notes |
|---|---|---|---|
| `get_photometry_wcs` | none | fw-new | Returns `{IMAGEW, IMAGEH, CRVAL1/2, CRPIX1/2, CD1_1..CD2_2}`, so the scope's own plate solution comes back as a WCS. |
| `check_photometry` | `{"magV": float, "offsetDeg": float}` | — | Defaults are about 10 mag and about 3.5°. |
| `get_annotate_result` | now takes `{"file_path": str}` | — | Metering items gain `is_variable`, `is_reference`, `is_overexposure`, `snr`, `star_type`. |
| `get_photometry_result_json` | ? | fw-new | Firmware string only; the app doesn't call it. |

### Mount and tracking

| Method | Params | Firmware | Notes |
|---|---|---|---|
| `start_track_object` | `{"x","y","width","height": int, "is_manual_selection": bool}` | — | ROI object tracking. `is_manual_selection` is new. |
| `stop_track_object` | `{"wide_cam": bool}` | fw-new | |
| `start_smart_follow` / `stop_smart_follow` | none / `{"wide_cam": bool}` | fw-new | Auto-follow. View-state `SmartFollow` stages: `idle`, `detecting`, `starting_track`, `tracking`. |
| `start_compass_auto_calibration` | none | fw-new | Event reports `covered`, `samples`. |
| New error codes | 104 invalid track params, 209 invalid track rect, 267 no image | | Add these to `docs/info` error codes. |

### Motion monitor / detection (security-cam style, new in this firmware)

| Method | Params | Firmware |
|---|---|---|
| `set_motion_detection` | `{"enable": bool, "wide_cam": bool, "area": int?}` | fw-new |
| `start_motion_monitor` / `stop_motion_monitor` | none observed | fw-new |
| setting `motion_monitor` | `{mode, return_to_origin, sensitivity, waiting_time, duration_min}` | |

There's also a new RTSP mode `MOTION_MONITOR`. Event `MotionDetection` returns
`points`. Monitor stages are `idle`, `detecting`, `tracking`, `returning`.
This is probably low priority for science use.

### View plans (`plan.py`)

- `set_view_plan` top level: `{plan_name, update_time_seestar, plan_target_af, viewplan_gohome, list}`.
- **New per-target fields**: `camera: {exp_ms:{stack_l}, stack}` (exposure per
  target), `second_camera` (wide-cam dual capture: `exp_ms:{stack_l, stack_l_auto}`,
  `stack:{scene_separate, scene_shooting_duration_min}`), `mount: {tracking}`,
  `camera_mode`, `ai_generated`. Plus the existing `mosaic {scale, angle, star_map_angle}`,
  `lp_filter`, `alias_name`, `target_id`, `start_min`, `duration_min`, `target_ra_dec`.
- **Restart form**: `set_view_plan` with `{plan_target_af, viewplan_gohome}` only.
- `clear_view_plan` (no params) is new in the enum.
- Plan results now report wide-cam output separately (`wide_state`, `wide_output_file`, ...).
- Firmware-only: `get_view_plan_stack_result`, `set_view_plan_target_name`,
  `set_view_plan_wide_setting`, `restore_view_plan_wide_setting` (all fw-new).

### `iscope_start_view` additions

New keys `goto_capt_type`, `goto_capture_settings: {stack_exp_ms}`, `star_type`.
These let you goto, then capture with a given sub length, in one call.

### Network and housekeeping

| Method | Params | Notes |
|---|---|---|
| `pi_station_scan` / `pi_station_list` | none | Returns networks `{ssid, sig_lev, freq, flags, ip, gateway, netmask}`. |
| `pi_station_select` / `pi_station_remove` | `{"ssid": str}` | Station-mode Wi-Fi management for the fleet. |
| `pi_station_open` / `pi_station_close` | none | |
| `pi_set_5g` | `[bool]` | Hotspot band. |
| `reset_setting` | `{"items": [...]}` | Factory-reset of settings groups. The firmware has prepare/commit/rollback internally. |
| `start_demonstrate` / `stop_demonstrate` | none | Demo mode. |
| `set_power_led_mode` | ? | Firmware string only (fw-new). |

### New settings keys (`set_setting` / `get_setting`)

`alpaca_enable`, `guest_mode`, `light_brightness`, `sky_replay`,
`user_stack_sim` (app calls it "mockMode": simulated stacking, **useful for
offline tests**), `comet_max_frame_num`, `annotation: {milkyway_lines, milkyway_background}`,
`preview.raw_bin2`, `exp_ms.more_exposure`, `enable_dark_library`. `ExposureTime`
gains 90 s and 120 s.

### Capability flags (useful for the mixed fleet)

`get_device_state` device block: `can_4k_quality`, `can_dual_capture`,
`can_motion_monitor`, `can_roi_smart_follow`, `can_wide_mosaic_8k`,
`can_dark_correction`, `can_comet_post_stack`, `can_adjust_brightness`.
seestarpy could use these to detect features instead of checking firmware
version numbers.

---

## P2: bigger findings

### The firmware ships an ASCOM Alpaca server

`/etc/zwo/Alpaca/` is a .NET 8 ASP.NET server built on ASCOM OmniSim
(Telescope, Camera, Focuser, FilterWheel and simulator devices), version
1.2.0-3 → 1.3.1-1. It's toggled by the `alpaca_enable` setting and talks to
port 4700 through `SeestarCtrl.dll`. Its JSON-RPC templates expose a
**single-exposure camera path** that seestarpy doesn't wrap:

```
start_exposure / stop_exposure
get_current_img {"compress":0,"img_type":"Raw"}
set_control_value ["Exposure", us] / ["Gain", g]
set_page ["preview"]            iscope_stop_view
scope_get_pierside  scope_get_track_mode  scope_set_track_mode ["..."]
scope_is_moving  scope_goto [ra, dec]  open_focuser / stop_focuser
get_focuser_state  pi_is_verified  test_connection
pi_set_time {..., "time_zone": "..."}
```

Ideas for seestarpy: (a) add `alpaca_enable` on/off, and document that
NINA/ASCOM clients can then drive the scope directly; (b) wrap the
`start_exposure` + `get_current_img` path for scripted single raw frames.
The Alpaca HTTP port isn't confirmed. OmniSim defaults to discovery on UDP
32227, so check live.

### Firmware OTA protocol (ports 4350 / 4361)

`ota_begin`, `ota_prepare_module`, `ota_get_session`,
`ota_get_current_manifest`, `ota_abort`, `ota_retry_upgrade`. Firmware
updating is out of scope, but `ota_get_current_manifest` (read-only)
could report per-module firmware versions across the fleet. `DevicePort`
also lists **4801 (FILE)** next to 4700/4554/4555/4800/4804.

### New hardware

`SeestarModel` adds IDs 5 and 6 under codenames `SA0V17P1` and `SA5V5P3`.
The firmware tarball has per-model folders for **S30 Plus** and **S80**.

### App-only (skip)

The app now has a cloud voice/AI assistant (`aichat/ten`, `coze`) that calls
device methods (goto, scope move, power off). It runs entirely in the app,
with nothing new on the firmware side.

---

## Suggested order

1. Fix and live-test `scope_speed_move` (P0).
2. `get_photometry_wcs`, `get_dark_files`, `start_create_calib_frame` and
   `enable_dark_library`, `fits_to_jpg`, `delete_image`: direct value for
   CrowdSky and the calibration work.
3. Extend `plan.py` with per-target exposure, `second_camera`, `mount`, and
   `clear_view_plan`.
4. Capability-flag helper in `status`/`ui`; new settings keys; new error codes.
5. Tracking/smart-follow, Wi-Fi station management, `alpaca_enable`.
6. Motion monitor, demo mode, OTA manifest: only if someone needs them.
