# Additional pre-print checks

This Moonraker component checks Spoolman data against print metadata. It can
check remaining weight, filament names, spool setup and estimated spool changes
against configured work hours. Failures with error severity cause an attempt to
pause the print; warnings and information are reported without blocking.
Spool data is cached during a check and cleared afterward.

The weight check needs per-tool `filament_weights`, referenced tool metadata
and remaining spool weights. Missing required data can fail preparation or a
check rather than allowing a print to proceed.

**Material compliance is not currently checked.** Although the component
reads `enable_material_check` and `material_mismatch_severity`, the check is
disabled in the implementation and a success message may still mention it.
Do not rely on that message as proof of material compatibility.

## Requirements and configuration

Configure Moonraker's Spoolman component, [`uboe_metadata`](uboe-metadata.md)
and this component. The remote method is registered only when Spoolman is
available. Use an active spool or a supported multi-tool/MMU mapping. Metadata
and extrusion sample points must be prepared for the current G-code; see the
metadata guide.

For example, add to `moonraker.conf`:

```ini
[uboe_metadata]

[additional_pre_print_checks]
enable_weight_check: True
weight_margin_grams: 5.0
enable_filament_name_check: False
filament_name_mismatch_severity: info
enable_spool_change_on_work_hours_check: True
work_hours_start: 08:00
work_hours_end: 18:00
spool_change_outside_work_hours_severity: error
enable_spoolman_setup_check: True
spoolman_setup_severity: error
```

Work-hours checking is enabled by default and requires both `work_hours_start`
and `work_hours_end` in `HH:MM` format; alternatively disable that check.
Spoolman setup checking is enabled by default and checks properties including
the spool's `printer_name` and `mmu_gate_map` extra fields. Configure it for
your installation or explicitly disable it. Filament-name checking is disabled
by default. The severity options shown default to `info`, `error` and `error`
respectively; use `warning` or `info` to report without making a mismatch an
error. Insufficient weight is treated as an error.

Call the registered remote method from an appropriate Klipper macro:

```gcode
{ action_call_remote_method("pre_print_checks") }
```

This is an asynchronous Moonraker remote call: do not assume it blocks the
remaining macro commands. Ensure the current print filename and spool mapping
are available and test the integration safely. The component attempts to
pause on a failed check or unexpected error and reports results through the
console and Moonraker log. A pause can itself fail; inspect the reported state.

After preparation succeeds, the component notifies the
[spool change estimator](spool-change-estimator.md), if enabled. Preparation
depends on the metadata and spool mapping, and should not be confused with a
guarantee that all checks passed.
