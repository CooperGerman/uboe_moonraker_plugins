# Uboe metadata

This Moonraker component enriches metadata after G-code processing. It provides
legacy filament weight/name backfills for supported older Moonraker and
PrusaSlicer metadata, object height extraction, and extrusion sample points
used by the pre-print checks and spool estimator.

Enable it with:

```ini
[uboe_metadata]
```

Sample point extraction expects a `UBOE_EXTRUSION_SAMPLE_POINTS` JSON footer
after `; EXECUTABLE_BLOCK_END`. Install and enable the
[Uboe Extrusion Samples OrcaSlicer plugin](https://cloud.orcaslicer.com/p/35fa38b7824f)
to add sample points when exporting or sending G-code. The plugin is not
included in this repository. At least two points are required for successful
enrichment. Without valid points, dependent pre-print preparation reports an
error. Check `moonraker.log` for details.

Newly processed files store an `extrusion_sample_points_ref` descriptor rather
than the entire list in Moonraker metadata. Points are loaded asynchronously
from the G-code footer when needed, concurrent loads are shared, and cached
points are released when the print ends. The loader also accepts legacy lists.

## Cleaning historical extrusion sample points

Users of older versions may have `extrusion_sample_points` stored in normal
G-code metadata and job history, making history requests large. The cleanup
utility migrates both locations. Stop Moonraker before applying the migration:

```bash
sudo systemctl stop moonraker
python3 ~/uboe_moonraker_plugins/tools/cleanup_extrusion_sample_points.py
python3 ~/uboe_moonraker_plugins/tools/cleanup_extrusion_sample_points.py --apply
sudo systemctl start moonraker
```

The Python command without `--apply` is a read-only dry run. The apply command
creates a timestamped backup beside `moonraker-sql.db`, updates current and
historical metadata, and compacts the database with `VACUUM`. Use
`--database /path/to/moonraker-sql.db` when the database is outside a standard
`printer_data` or `moonraker_data` directory.
