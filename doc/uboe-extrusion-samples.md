# Uboe Extrusion Samples

Uboe Extrusion Samples is an OrcaSlicer post-processing plugin. It adds
structured extrusion samples to exported or sent G-code so the Uboe spool
change estimator can estimate upcoming spool changes.

## What it adds

The plugin reads Uboe metadata, the preceding layer marker, and `M73` progress
data, then inserts a `UBOE_EXTRUSION_SAMPLE_POINTS` JSON marker after
`; EXECUTABLE_BLOCK_END`. Each sample records its source line, extruder ID,
extruded volume, remaining time, progress, and layer. The marker is part of the
final G-code and is not shown in OrcaSlicer's preview.

Samples are decimated independently per extruder: the first and final points
are kept, and intermediate points are kept after at least 25 mm³ of additional
cumulative extrusion. This is about 10.4 mm of 1.75 mm filament. A larger
interval makes a smaller marker but can make the estimator's nearest-point
time and layer estimates coarser.

Exports without the required markers fail with a recoverable error. Use a
compatible Uboe profile that emits `UBOE_METADATA`, `BEFORE_LAYER_CHANGE`,
`M73`, and `EXECUTABLE_BLOCK_END`.

## Use with the spool change estimator

The [Uboe metadata component](uboe-metadata.md) reads the sample marker, and
the [spool change estimator](spool-change-estimator.md) combines those samples
with Spoolman spool data and the current extruder position. Estimates are
reported during a print; they are not a guarantee of actual runout time.

Subscribe to [Uboe Extrusion Samples on OrcaCloud](https://cloud.orcaslicer.com/app/plugins/shared-plugins/3e705a41-68c8-465a-95ac-d4da1f09feda)
and activate it from **File > Plugins** in OrcaSlicer. The plugin source and
its MIT license are in [`orca_plugins/`](../orca_plugins/).
