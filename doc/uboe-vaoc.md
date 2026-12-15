# Experimental automatic VAOC

This component uses OpenCV to compare the T0 and T1 nozzle holes in RatOS
VAOC camera snapshots. It is **experimental and not validated for printer
motion**. Dirty or obstructed holes may be rejected or incorrectly located;
cleaning, better lighting, or further detector work may be necessary. Do not
rely on it for unattended calibration. No machine-specific calibration values
are included.

## Algorithm

The following describes the experimental implementation in this checkout,
not necessarily the version installed on a printer. Each T0 selection is
measured and, if necessary, moved to center the nozzle hole on the camera.
T1 is then measured and corrected toward the same center. Both centering and
the relative nozzle residual must pass on consecutive tool reloads.

```mermaid
flowchart TD
    A["Start: align existing VAOC or start VAOC"] --> B["Check printer and settings; journal original XY offsets and T0 control point"]
    B --> C["Load T0 at VAOC control point; capture and detect three frames"]
    C --> C1{"T0 centered?"}
    C1 -- No --> C2["Review or automatically center T0, then remeasure"]
    C2 --> C
    C1 -- Yes --> D["Load T1 at VAOC control point; capture and detect three frames"]
    D --> E{"Both detections valid and each set repeatable?"}
    E -- No --> F["Pause for intervention"]
    F -- Retry --> C
    F -- Abort --> R["Attempt to restore original offsets and control point; leave VAOC open"]
    E -- Yes --> G["Map T1 - T0 pixel displacement to XY; negate for correction"]
    G --> H{"Both nozzles centered and residual below tolerance?"}
    H -- Yes --> I{"Enough consecutive stable iterations?"}
    I -- No --> C
    I -- Yes --> J["Show both images for final approval"]
    J -- Retry --> C
    J -- Abort --> R
    J -- Accept --> K["Accept offsets; end VAOC only in start mode"]
    H -- No --> L["Limit correction step"]
    L --> O{"Within cumulative safety limit?"}
    O -- No --> R
    O -- Yes --> M["Review correction, or apply automatically in explicit full-auto mode"]
    M -- Retry --> C
    M -- Abort --> R
    M -- Approve --> N["Recheck printer state; apply correction"]
    N --> C
```

Detection failures and frame disagreement pause the run in the default mode; in
full-auto they are retried automatically up to three times before intervention.
Other errors and
iteration or motion-limit exhaustion attempt to restore the original offsets
and T0 control point. If restoration fails, the journal remains for recovery.
The default mode requires review of each detected correction. Full-auto is a
separate explicit opt-in; a stable result always requires final approval.
Neither review proves the calibration or detection is accurate.

```mermaid
flowchart TD
    A["Snapshot and expected nozzle diameter"] --> B["Find outer sock circle near image center"]
    B --> C{"Circle result?"}
    C -- Missing --> D["Try saturated-color candidate, independent of hue"]
    C -- Ambiguous --> H["Reject frame and request intervention"]
    C -- Valid --> E["Search for a partial hole circle near sock center"]
    D -- Unique candidate --> E
    D -- Missing or ambiguous --> H
    E --> F["Refine hole center using radial edge contrast"]
    F --> G{"Candidate clear and consistent with circle?"}
    G -- No --> H
    G -- Yes --> I["Return center with mandatory review flag"]
    E -. "Ambiguous or missing hole" .-> H
```

For each tool, all three detections must succeed and every pair must be
strictly closer than `repeatability_mm` in calibrated XY. The representative
is an actual captured frame, not an averaged position. This guards
repeatability, not systematic bias or repeatability after tool changes.

## Setup

The regular installer links `uboe_vaoc.py` into Moonraker. The repository must
remain at that location because the component also reads its `tools/` worker
and `web/` review page. Install OpenCV and NumPy for the interpreter selected
by `vision_python` (for example, Debian's `python3-opencv` and `python3-numpy`);
the Moonraker virtualenv does not itself need OpenCV. The installer links
[`config/uboe_vaoc.cfg`](../config/uboe_vaoc.cfg) into `~/printer_data/config`
by default. Set `UBOE_VAOC_CFG_DIR` when running the installer to select a
different destination; existing customized files are preserved. Add an include
for the chosen file to the Klipper configuration after the RatOS VAOC macros,
then restart Klipper and Moonraker when safe after configuring them.

When the four existing StealthBurner white effects `sbl_set_logo_leds`,
`sbl_set_nozzle_leds`, `sbr_set_logo_leds`, and `sbr_set_nozzle_leds` are
configured, the plugin enables them for VAOC and temporarily pauses the
corresponding rainbow effects. It restores their prior enabled states when
the plugin ends the VAOC session. Aborting alignment leaves VAOC and the
lighting active until the session is ended. Other LED effects, including error
effects, are not stopped and may still affect the displayed color. If the
white effects are unavailable, VAOC reports that lighting was not changed.
Ending VAOC outside the plugin bypasses its lighting cleanup; after a safe
manual exit, `_UBOE_VAOC_LIGHTS ENABLE=0` restores the remembered states.

Add a section to Moonraker's configuration, replacing **all** calibration
placeholders with measured values:

```ini
[uboe_vaoc]
snapshot_url: http://127.0.0.1:8080/?action=snapshot
vision_python: /usr/bin/python3
image_width: <snapshot width in pixels>
image_height: <snapshot height in pixels>
pixels_per_mm: <measured pixels per mm>
outer_diameter_mm: <measured visible sock outer diameter in mm>
max_hole_offset_mm: 1.5
pixel_to_xy: <a>,<b>,<c>,<d>
max_iterations: 10
stable_iterations: 3
tolerance_mm: 0.03
# repeatability_mm: 0.015  # optional; defaults to half of tolerance_mm
max_step_mm: 0.5
max_total_mm: 2
settle_seconds: 2
allow_unverified_motion: False
# full_auto: False  # experimental; requires allow_unverified_motion: True
# review_url: /server/uboe_vaoc/review
# prompt_mode: auto  # auto suppresses dialogs when the review iframe is configured; always keeps them
# snapshot_archive_enabled: True
# snapshot_archive_backend: local  # local (default) or nextcloud
# snapshot_archive_dir: ~/printer_data/uboe_vaoc_snapshots
# snapshot_archive_credentials: ~/.config/uboe-vaoc/nextcloud.json  # Nextcloud only
# snapshot_archive_prune_uploaded: True  # Nextcloud only: delete local copies after verified upload
```

## Snapshot archive

Archiving is enabled by default and stores snapshots locally in the Moonraker
data directory under `uboe_vaoc_snapshots`. Set `snapshot_archive_dir` to
choose another private directory, or set `snapshot_archive_enabled: False` to
disable it. Archive options are Moonraker configuration settings, not per-run
overrides. Re-run the installer when upgrading to add the archive helper, then
restart Moonraker when safe.

To also upload to Nextcloud, set `snapshot_archive_backend: nextcloud` and
`snapshot_archive_credentials` to a private JSON file (default location ~/.config/uboe-vaoc/nextcloud.json):

```json
{"share_url": "https://nextcloud.example/s/SHARETOKEN", "share_password": "optional"}
```

Omit `share_password` if the share has no password. The HTTPS public folder
share must permit both uploading and reading files. Keep the credentials file
outside Git and readable only by the Moonraker user (mode 600).
For compatibility, an existing configuration specifying
`snapshot_archive_credentials` without a backend selects Nextcloud. Set
`snapshot_archive_backend: local` explicitly to keep local-only archiving even
when credentials are configured. When archiving is disabled no backend is used.

Each archived record stores the original snapshot alongside its
`record.json`, which doubles as a training annotation:

- **context fields**: `source` (`automatic_vaoc` or
  `assisted_vaoc_calibration`), `tool`, `sample`, `capture_attempt`,
  `iteration`, `mode`, `position` (machine coordinates), `nozzle_diameter_mm`
  (the configured/saved diameter for that tool), and the sanitized `settings`
  used for the run (resolution, pixel scale, tolerances, motion limits).
- **vision outcome**: `vision_operation` (`detect` or `calibration_detect`),
  `vision_outcome` (`detected` or `error`).
- **labels** (when `vision_outcome` is `detected`): a `detection` object with
  `center_px` and `radius_px` (the nozzle hole circle in image pixels),
  `outer_circle_px` (center X, center Y, radius of the outer sock circle),
  `outer_method` (`circle`, `targeted_circle` or `saturated_color`),
  `edge_support` (fraction of edge-supported samples along the hole circle),
  `nozzle_diameter_candidates_mm` (the two independent hole-size estimates),
  and `requires_confirmation`. Together with the run `position` and
  `settings.pixels_per_mm`, these give full pixel-to-millimeter ground truth.
- **errors** (when `vision_outcome` is `error`): `vision_error` and optionally
  `vision_error_code`, so failed images can be curated as negatives or used
  for hard-example mining.

Snapshots are archived after image recognition so every image carries its
detection outcome; if archiving fails, the alignment fails and attempts to
restore its original offsets. In Nextcloud mode a
background worker uploads the image and JSON metadata, reads them back to
verify their checksums, and retries failures. Switching an existing local
archive to Nextcloud also uploads its previously saved, unuploaded records.
The review page and status API show the backend, upload status and incomplete
records; upload failures are also logged. Runs track counters for captures,
iterations, corrections, centering moves, ring recaptures, detection
failures, automatic retries, accepted and operator-approved fallbacks, and
operator interventions; the review page summarizes them in a **Run recap**
row after a run completes, and the status API exposes them as `run_stats`.
Local copies are retained after
upload: monitor disk space and manage retention manually. After a crash,
complete partial records are recovered on restart; incomplete records are
reported for manual inspection and are not uploaded.

Images contain camera data and metadata includes printer position and settings.
The archive directory must be private (mode 700); protect its backups and any
Nextcloud share accordingly. Do not delete records awaiting upload if they
must be retained remotely.

`pixel_to_xy` is a row-major 2×2 matrix mapping a **raw snapshot pixel
displacement** to the XY machine displacement that produced it. To measure it,
with a homed, safe printer and a manually started VAOC session, record one
identifiable nozzle point in an unscaled snapshot; supervised small known
positive X and Y jogs, returning to the starting position between each, give
the two pixel-displacement-per-mm columns of matrix `S`. Invert `S` to obtain
`pixel_to_xy`; verify both signs and axes with additional small jogs before
use. Measure `pixels_per_mm` independently at the nozzle plane, and use the
actual visible circular boundary for `outer_diameter_mm`. The detector allows
outer radii within 15% of the configured size; if the circle is incomplete,
it can fall back to a targeted circle search or a saturated-color candidate
independent of hue. Each snapshot using a fallback requires operator approval
in the default mode; full-auto mode accepts validated fallback detections
automatically and reports the method in its status. Low
saturation socks and poor lighting may not work with the color fallback; the
edge-based circle search still applies. Multiple plausible candidates are
rejected. Sock color does not determine nozzle size: the saved `nozzle_sizes`
is used for each tool. Every detection-driven move in the default mode requires
review.
An explicitly configured `outer_diameter_mm` takes precedence over the diameter
stored with camera calibration after Moonraker restarts; the stored transform
and pixel scale remain in use. The selected boundary must be suitable for both tools.
The detector allows the hole to be off-center by `max_hole_offset_mm`; camera tilt and perspective
may invalidate a single scale or matrix. Recalibrate after changing the camera,
resolution, focus, or nozzle height. The saved RatOS `nozzle_sizes` provides
the expected hole diameter for each tool.

## Assisted camera calibration

Start the regular VAOC session, home T0, and place T0 above the camera. Then open
`/server/uboe_vaoc/review` or run `UBOE_AUTO_VAOC_CALIBRATE JOG_MM=0.5`.

The review page records T0's origin, positive X and Y displacement, and the
machine-space pixel scale. If `allow_unverified_motion: False`, the page pauses
for each axis sample. Mainsail prompt buttons perform the bounded jog and
capture, then return T0 to the origin and confirm the measured position; no
console command is needed. On abort or error, the manual mode does not move T0
automatically; return it to the saved VAOC origin if a jog was in progress. If
`allow_unverified_motion: True`, the wizard performs bounded positive and
return X/Y jogs automatically with position, homing, tool-state and idle-printer
guards, and attempts a guarded return to the origin on failure.

`allow_unverified_motion` defaults to `False`. A single calibration can opt in
to automatic jogs explicitly with
`UBOE_AUTO_VAOC_CALIBRATE JOG_MM=0.5 ALLOW_UNVERIFIED_MOTION=True`; this does
not change the persistent Moonraker configuration. The review page can start
alignment directly after calibration is accepted. VAOC remains open in align
mode and must be ended using the normal VAOC controls when safe. Calibration
previews orient machine +X to the right and +Y upward; the original camera
snapshots in the archive remain unmodified.

The transform uses the measured machine XY position at each capture, rather
than assuming the requested jog distance was achieved exactly. Both samples
must be positive, axis-aligned movements between 0.1 and 2 mm. The review page
defaults to 0.5 mm and asks for path-clear confirmation above 1 mm. Before
selecting a larger jog, verify the full path is clear and the nozzle remains
visible to the camera. Calibration
captures are archived before image recognition.
Alignment and calibration wait at least two seconds after motion completes
before capturing; `settle_seconds` can request a longer delay.

The proposed `pixel_to_xy` matrix and `pixels_per_mm` value are shown for
review. Accepting stores them in Moonraker's database and applies them without
changing `moonraker.conf` or restarting services. A result can be retried or
aborted before persistence. The wizard does not edit `moonraker.conf`; copy the
reviewed values into it later if they should become static printer defaults.
Calibration is machine- and camera-specific, so verify an accepted result with
known jogs and a nozzles-alignment test before printing.

Use **Discard calibration** on the review page to remove the saved camera
transform and return to the values in `moonraker.conf`. This does not change
nozzle offsets or delete archived snapshots. Discard is unavailable while an
alignment, calibration, or recovery operation is active.

The review page displays the native MJPEG feed through Mainsail's same-origin
`/webcam/?action=stream` proxy. This preview is independent of the snapshots
used for detection.
When a stored transform is available, the canvas presents machine +X to the
right and +Y upward. This transform is display-only; archived and detector
snapshots remain in their original camera orientation. The camera cover may be
closed outside a VAOC session.

## Operation and safety

Home all axes, make the VAOC area safe, and ensure the printer is idle and T0
is the RatOS default tool. Invoke `UBOE_AUTO_VAOC_ALIGN` for an already active
VAOC session, or `UBOE_AUTO_VAOC_START` to start one. `UBOE_FULL_AUTO_VAOC
[FINAL_CONFIRMATION=True] [tuning options...]` is a convenience macro that
runs full-auto alignment in an existing session with
`ALLOW_UNVERIFIED_MOTION=True`; with `FINAL_CONFIRMATION=True` (the default)
it converges, prints a result summary to the console with pointers to the
review-page snapshots, and raises a Mainsail prompt for the final accept;
`FINAL_CONFIRMATION=False` skips even the final prompt (fully unattended,
experimental). These macros schedule
asynchronous work: they **do not wait** for completion and must not be used
inline in a print expecting a blocking calibration. The operator must remain
present and keep other clients from moving the printer or changing VAOC state.

When detection fails, a Mainsail prompt offers Retry or Abort. Before every
correction, the default configuration asks the operator to verify the two
detected holes. For final acceptance the review page displays T0 and T1 side
by side, with the camera-center crosshair and detected holes marked. Mainsail
prompts display the review address as text; open it on the Mainsail host.
`UBOE_AUTO_VAOC_SHOW` reopens the current prompt. Buttons are also available
on the review page. Access requires the same Moonraker authorization and
reverse-proxy access as other Moonraker endpoints.
After acceptance, the page displays the completed result and available actions.
In align mode, VAOC is left open and must be ended using the normal VAOC
controls when it is safe to do so.

The review page displays the current Klipper VAOC session separately from the
last automation result. After an abort, it offers a new calibration when VAOC
is open, the printer is idle, and all axes are homed. Otherwise, check the
printer state and start normal VAOC when safe before trying again. An abort may
leave T0 away from the calibration origin; inspect and return it safely before
starting another run.

When idle, the review page also offers **Start VAOC** or **Quit VAOC** based on
the live Klipper session state. These controls invoke `UBOE_VAOC_START` or
`UBOE_VAOC_END` through guarded macros, may move the printer, and require
confirmation. They are unavailable during automation, recovery, or printing.
Quitting preserves the prior VAOC completion flag. The request schedules the
operation and returns before homing or movement finishes; monitor **Session
action** and the live VAOC state for completion or errors. A network timeout
does not prove an operation stopped, so check the state before retrying.
If an alignment is paused for intervention, choose **Abort and restore**
and wait for recovery to finish before quitting VAOC.

To display the review page inside Mainsail's webcam panel, add a webcam in
Interface Settings → Webcams with service **HTML Iframe**, stream URL
`/server/uboe_vaoc/review`, and an empty snapshot URL. Select it from the
webcam panel's menu; the embedded page may need scrolling. This creates a
Moonraker webcam entry, but it is not a camera and cannot provide snapshots
for timelapses. With the default `prompt_mode: auto`, an enabled iframe entry
with the matching relative review URL suppresses automatic Mainsail dialogs;
status updates and console notices remain available. A configured iframe is
not necessarily selected or visible, so select it in Mainsail to receive the
review controls. Set `prompt_mode: always` to keep automatic dialogs, or run
`UBOE_AUTO_VAOC_SHOW` to explicitly reopen the current dialog. Mainsail prompts
do not automatically open the panel.

Each nozzle measurement uses three snapshots; if any pair differs by
`repeatability_mm` or more in calibrated XY, the run pauses for intervention.
If the ring is missing, up to two additional snapshots are taken without moving;
ambiguous detections still stop immediately and all three accepted snapshots
must pass the same repeatability check.
The intervention message reports the tool, maximum measured frame-to-frame
spread, and the configured limit; a visually plausible individual frame does
not establish repeatability.
If omitted, `repeatability_mm` defaults to half of the effective
`tolerance_mm`. It can be configured or overridden independently, from
0.0005 mm up to `tolerance_mm`. Determine it from repeatability
measurements, not just from whether a run passes.
Convergence requires consecutive measurements with each nozzle's camera-center
error and the relative nozzle error strictly below `tolerance_mm`. T0 is
rechecked and recentered if necessary after each selection; T1 is likewise
rechecked and corrected after each selection. T0 centering changes the saved
XY control point; acceptance retains the new control point and nozzle offsets.
In manual mode, each correction is approved before motion, then a fresh image
is shown for post-move review before another correction or tool change. Retry
captures another image without moving; abort restores the journaled values.
Corrections are limited to `max_step_mm` each and `max_total_mm` cumulatively.
Only after explicit acceptance does the start mode end VAOC; align mode leaves
the existing session open. Abort or an error attempts to restore the original
saved XY offsets and T0 XY control point, and leave VAOC open. An interrupted or failed restoration
leaves a persistent recovery journal; use the Restore button or
`UBOE_AUTO_VAOC_ABORT` after Klipper reconnects, and verify offsets and printer
state before printing. If Klipper or VAOC fails during shutdown, leaving the
session open cannot be guaranteed.

Each run can override `max_iterations`, `stable_iterations`, `tolerance_mm`,
`repeatability_mm`, `max_step_mm`, `max_total_mm`, `settle_seconds`,
`pixels_per_mm`, `outer_diameter_mm`, `max_hole_offset_mm`, `pixel_to_xy`,
`image_width`, `image_height`, `allow_unverified_motion`, and `full_auto`, for example
`UBOE_AUTO_VAOC_ALIGN STABLE_ITERATIONS=4 TOLERANCE_MM=0.02`. Alternatively
POST JSON to `/server/uboe_vaoc/start`, e.g.
`{"mode":"align","stable_iterations":4,"tolerance_mm":0.02}`; `mode` is
`align` or `start`. Status and decisions are available through GET
`/server/uboe_vaoc/status` and POST `/server/uboe_vaoc/action` with an
`action` of `retry`, `approve`, `accept`, or `abort` when valid. The equivalent
Klipper remote methods are `uboe_vaoc_auto_align`, `uboe_vaoc_auto_start`,
and `uboe_vaoc_action`.

To opt into full-auto for one run, use
`UBOE_AUTO_VAOC_ALIGN FULL_AUTO=True ALLOW_UNVERIFIED_MOTION=True` or select
**Full auto** on the review page with `allow_unverified_motion: True` configured.
Full-auto converges without intermediate operator prompts: it accepts validated
fallback detections automatically, retries transient detection failures up to
three times on its own, and only breaks to operator intervention when retries
are exhausted. It retains motion limits, repeatability checks, abort/recovery,
and the mandatory final approval. Each detected frame
must have an outer circle, adequate edge support, and two hole-fit diameter
estimates within 20% of the configured nozzle size; sustained mismatches or
failed detections pause for intervention before a correction. A size mismatch
reports the tool, configured diameter, both estimates and the permitted range.
Full-auto still enforces the hole and size checks, repeatability, and
final approval. These fallbacks have not been validated for autonomous motion.

The two fits share a size prior and are not independent measurements; they can
agree on an incorrect feature or fail to detect a wrong nozzle. The edge score
is not a calibrated confidence measure. Full-auto has not been physically
validated for autonomous corrections: supervise it and verify calibration and
nozzle identity independently before printing.
