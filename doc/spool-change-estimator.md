# Spool change estimator

Estimates upcoming spool changes while a print is active, using extrusion
sample points, Spoolman spool data and the current extruder position. Estimates
are reported to the console; they are not a guarantee of actual runout time.

## Setup and operation

The estimator requires extrusion sample points in each G-code file. Install
and enable the [Uboe Extrusion Samples OrcaSlicer plugin](https://cloud.orcaslicer.com/p/35fa38b7824f),
then re-export or re-send the sliced G-code so it contains the
`UBOE_EXTRUSION_SAMPLE_POINTS` footer. See
[uboe metadata](uboe-metadata.md) for the required footer and troubleshooting.

Configure [additional pre-print checks](additional-pre-print-checks.md),
[uboe metadata](uboe-metadata.md) and Spoolman first, then add:

```ini
[spool_change_estimator]
trigger_distance: 5
```

`trigger_distance` is in meters of extruded filament per referenced extruder;
the default is 5 m and the minimum is 0.05 m. The estimator starts tracking a
job when printing starts, but waits for the pre-print checks' preparation event
before estimating. It reports the next estimated time, ETA and layer if the
required spool data and sample points are available.

Klipper macros can also request an estimate with
`{ action_call_remote_method("uboe_spool_change_estimate") }`. The component
reports when there is no active print or preparation has not completed.
It uses a 1.75 mm filament diameter for its volume calculation.
