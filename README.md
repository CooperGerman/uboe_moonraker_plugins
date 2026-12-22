# Uboe Moonraker plugins

Moonraker components for print preparation, spool monitoring, metadata,
maintenance, and experimental RatOS nozzle alignment. The repository also
includes an OrcaSlicer post-process for extrusion sampling. Features depend on
Moonraker, Klipper, and the relevant printer configuration; see each guide
before enabling a component.

## Plugins

| Plugin | Overview |
| --- | --- |
| [Additional pre-print checks](doc/additional-pre-print-checks.md) | Check spool availability, filament names, setup and estimated runout times. |
| [Spool change estimator](doc/spool-change-estimator.md) | Report estimated spool changes during a print. |
| [Uboe metadata](doc/uboe-metadata.md) | Enrich G-code metadata and load extrusion sample points on demand. |
| [Uboe Extrusion Samples](doc/uboe-extrusion-samples.md) | OrcaSlicer post-process that adds sample points for the spool change estimator. |
| [Uboe updates](doc/uboe-updates.md) | Check configured repositories for updates, report status in the console and offer updates. |
| [Automatic VAOC](doc/uboe-vaoc.md) | Experimental, operator-reviewed RatOS nozzle alignment with snapshot archiving. |

**Automatic VAOC is experimental:** the default requires operator review for
each correction; explicitly enabled full-auto converges autonomously, retrying
transient detection failures itself, but still demands final approval and
breaks to the operator when retries are exhausted. Final
approval is always required. It is not validated for unattended printer motion.

## Installation and setup

Clone and install on the Moonraker host:

```bash
cd ~
git clone https://github.com/CooperGerman/uboe_moonraker_plugins.git
cd uboe_moonraker_plugins
./install.sh
```

Alternatively, run `make setup` in the clone. The installer links root Python
files into `~/moonraker/moonraker/components` and installs `requirements.txt`
in `~/moonraker-env`. Keep the checkout in place: VAOC also uses files from
its `tools/` and `web/` directories. The installer also links the VAOC Klipper
config; see the [VAOC guide](doc/uboe-vaoc.md#setup) for choosing its location
and adding the include.

For Moonraker update management, add:

```ini
[update_manager uboe_moonraker_plugins]
type: git_repo
path: ~/uboe_moonraker_plugins
origin: https://github.com/CooperGerman/uboe_moonraker_plugins.git
install_script: install.sh
managed_services: moonraker
is_system_service: False
primary_branch: main
```

Install the files first, then configure the components you want in
`moonraker.conf` and follow their guides for dependencies and Klipper macros.
Restart Moonraker when safe after installation or configuration. Some
components need additional Klipper configuration and a Klipper restart.
Do not restart services or move the printer during a print.

## Future work

- Validate VAOC detection, calibration, repeatability and safety across more
  nozzles, lighting conditions and machines before relying on autonomous
  corrections.
- Restore and validate material-compliance checking; the current pre-print
  implementation does not perform it.

These are areas for investigation, not commitments or supported features.

## Contributing

Issues and pull requests are welcome. For a substantial change, describe the
problem and proposed approach in an issue first. Fork the repository if needed,
create a focused branch from the intended target branch, make the change with
tests and documentation, and run the relevant checks. Open a pull request
against the appropriate branch describing the change, validation and any
hardware or compatibility risks. Respond to review feedback and update the
branch until the maintainers can review and merge it. Do not include secrets,
private printer configuration or identifiable camera images in contributions.

AI-assisted contributions are welcome; see [AGENTS.md](AGENTS.md) for
repository-specific guidance and safety constraints.
