# Experimental automatic VAOC

This component uses OpenCV to compare the T0 and T1 nozzle holes in RatOS
VAOC camera snapshots. It is **experimental and not validated for printer
motion**. Dirty or obstructed holes may be rejected or incorrectly located;
cleaning, better lighting, or further detector work may be necessary. Do not
rely on it for unattended calibration. No machine-specific calibration values
are included.

## Algorithm

The following describes the experimental implementation in this checkout,
not necessarily the version installed on a printer. It finds the sock to
constrain the image search; it does not physically center the sock.

```mermaid
flowchart TD
    A["Start: align existing VAOC or start VAOC"] --> B["Check printer and settings; journal original XY offsets"]
    B --> C["Load T0 at VAOC control point; capture and detect three frames"]
    C --> D["Load T1 at VAOC control point; capture and detect three frames"]
    D --> E{"Both detections valid and each set repeatable?"}
    E -- No --> F["Pause for intervention"]
    F -- Retry --> C
    F -- Abort --> R["Attempt to restore original offsets; leave VAOC open"]
    E -- Yes --> G["Map T1 - T0 pixel displacement to XY; negate for correction"]
    G --> H{"Residual below tolerance?"}
    H -- Yes --> I{"Enough consecutive stable iterations?"}
    I -- No --> C
    I -- Yes --> J["Show both images for final approval"]
    J -- Retry --> C
    J -- Abort --> R
    J -- Accept --> K["Accept offsets; end VAOC only in start mode"]
    H -- No --> L["Limit correction step"]
    L --> O{"Within cumulative safety limit?"}
    O -- No --> R
    O -- Yes --> M["Require operator review of detected holes and correction"]
    M -- Retry --> C
    M -- Abort --> R
    M -- Approve --> N["Recheck printer state; apply correction"]
    N --> C
```

Detection failures and frame disagreement pause the run; other errors and
iteration or motion-limit exhaustion attempt to restore the original offsets.
If restoration fails, the journal remains for recovery. Every correction
requires review with the current experimental detector, even when
`allow_unverified_motion` is enabled. A stable result also requires final
approval; neither review proves the calibration or detection is accurate.

```mermaid
flowchart TD
    A["Snapshot and expected nozzle diameter"] --> B["Find outer sock circle near image center"]
    B --> C{"Circle result?"}
    C -- Missing --> D["Try red-sock color candidate"]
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
the Moonraker virtualenv does not itself need OpenCV.

The installer links [`config/uboe_vaoc.cfg`](../config/uboe_vaoc.cfg) to
`~/printer_data/config/uboe_vaoc.cfg` by default. To choose another destination,
create `~/.config/uboe-moonraker-plugins/vaoc-config-path` before running the
installer, containing exactly one **absolute file path** on one line. The
destination's parent directory must already exist. For example:

```text
/home/example/printer_data/config/custom/uboe_vaoc.cfg
```

Existing files and symlinks are preserved, not replaced. If the destination
already exists and is not the expected link, the installer warns; check the
file manually for updates, including safety changes. A correctly linked file
tracks updates in the repository. Changing the destination does not remove
older links or includes.

Add the corresponding `[include ...]` to the Klipper configuration yourself,
after the RatOS VAOC macros. Do not include the same macros twice (including
through a wildcard). Configure the Moonraker component separately below, then
restart Klipper and Moonraker when safe.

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
settle_seconds: 1
allow_unverified_motion: False
# review_url: /server/uboe_vaoc/review
# snapshot_archive_enabled: True
# snapshot_archive_backend: local  # local (default) or nextcloud
# snapshot_archive_dir: ~/printer_data/uboe_vaoc_snapshots
# snapshot_archive_credentials: ~/.config/uboe-vaoc/nextcloud.json  # Nextcloud only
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

The archive saves each original snapshot and capture metadata locally before
recognition, including failed detections. If local saving fails, the alignment
fails and attempts to restore its original offsets. In Nextcloud mode a
background worker uploads the image and JSON metadata, reads them back to
verify their checksums, and retries failures. Switching an existing local
archive to Nextcloud also uploads its previously saved, unuploaded records.
The review page and status API show the backend, upload status and incomplete
records; upload failures are also logged. Local copies are retained after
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
it can fall back to a red-sock color candidate that always requires review.
This fallback is not applicable to all sock colors or lighting conditions.
The detector allows the hole to be off-center by `max_hole_offset_mm`; camera tilt and perspective
may invalidate a single scale or matrix. Recalibrate after changing the camera,
resolution, focus, or nozzle height. The saved RatOS `nozzle_sizes` provides
the expected hole diameter for each tool.

## Operation and safety

Home all axes, make the VAOC area safe, and ensure the printer is idle and T0
is the RatOS default tool. Invoke `UBOE_AUTO_VAOC_ALIGN` for an already active
VAOC session, or `UBOE_AUTO_VAOC_START` to start one. These macros schedule
asynchronous work: they **do not wait** for completion and must not be used
inline in a print expecting a blocking calibration. The operator must remain
present and keep other clients from moving the printer or changing VAOC state.

When detection fails, a Mainsail prompt offers Retry or Abort. Before every
correction, the default configuration asks the operator to verify the two
detected holes. For final acceptance the review page displays T0 and T1 side
by side, with the T0 reference crosshair and detected holes marked. Mainsail
prompts display the review address as text; open it on the Mainsail host.
`UBOE_AUTO_VAOC_SHOW` reopens the current prompt. Buttons are also available
on the review page. Access requires the same Moonraker authorization and
reverse-proxy access as other Moonraker endpoints.
After acceptance, the page displays the completed result without action buttons.
In align mode, VAOC is left open and must be ended using the normal VAOC
controls when it is safe to do so.

To display the review page inside Mainsail's webcam panel, add a webcam in
Interface Settings → Webcams with service **HTML Iframe**, stream URL
`/server/uboe_vaoc/review`, and an empty snapshot URL. Select it from the
webcam panel's menu; the embedded page may need scrolling. This creates a
Moonraker webcam entry, but it is not a camera and cannot provide snapshots
for timelapses. Mainsail prompts do not automatically open the panel.

Each nozzle measurement uses three snapshots; if any pair differs by
`repeatability_mm` or more in calibrated XY, the run pauses for intervention.
If omitted, `repeatability_mm` defaults to half of the effective
`tolerance_mm`. It can be configured or overridden independently, from
0.0005 mm up to `tolerance_mm`. Determine it from repeatability
measurements, not just from whether a run passes.
Convergence requires consecutive measurements strictly below `tolerance_mm`.
Corrections are limited to `max_step_mm` each and `max_total_mm` cumulatively.
Only after explicit acceptance does the start mode end VAOC; align mode leaves
the existing session open. Abort or an error attempts to restore the original
saved XY offsets and leave VAOC open. An interrupted or failed restoration
leaves a persistent recovery journal; use the Restore button or
`UBOE_AUTO_VAOC_ABORT` after Klipper reconnects, and verify offsets and printer
state before printing. If Klipper or VAOC fails during shutdown, leaving the
session open cannot be guaranteed.

Each run can override `max_iterations`, `stable_iterations`, `tolerance_mm`,
`repeatability_mm`, `max_step_mm`, `max_total_mm`, `settle_seconds`,
`pixels_per_mm`, `outer_diameter_mm`, `max_hole_offset_mm`, `pixel_to_xy`,
`image_width`, `image_height`, and `allow_unverified_motion`, for example
`UBOE_AUTO_VAOC_ALIGN STABLE_ITERATIONS=4 TOLERANCE_MM=0.02`. Alternatively
POST JSON to `/server/uboe_vaoc/start`, e.g.
`{"mode":"align","stable_iterations":4,"tolerance_mm":0.02}`; `mode` is
`align` or `start`. Status and decisions are available through GET
`/server/uboe_vaoc/status` and POST `/server/uboe_vaoc/action` with an
`action` of `retry`, `approve`, `accept`, or `abort` when valid. The equivalent
Klipper remote methods are `uboe_vaoc_auto_align`, `uboe_vaoc_auto_start`,
and `uboe_vaoc_action`.

The experimental radial-edge hole detector always requires per-correction
review, regardless of `allow_unverified_motion`; it has not been validated
for autonomous corrections. Final approval is also always required.
It is unsafe until detection and calibration have been validated on the actual
machine; the vision edge score is not a calibrated confidence measure.
