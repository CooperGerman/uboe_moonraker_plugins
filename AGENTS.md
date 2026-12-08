# Guidance for coding agents

This repository contains Moonraker components that interact with real printers.
Read [README.md](README.md) and the relevant guide in [doc/](doc/) before
changing a component. Follow the user's instructions and preserve unrelated
worktree changes.

## Repository map

- Root Python files are Moonraker components, except `uboe_vaoc_archive.py`,
  which is a helper for `uboe_vaoc.py`. `install.sh` links root Python files
  into Moonraker's components directory.
- `tools/vaoc_vision.py` runs in the configured vision interpreter;
  `web/vaoc-review.html` is served by the VAOC component.
- `config/uboe_vaoc.cfg` contains Klipper macros and motion guards.
- `tests/` contains Python `unittest` tests; components are tested with mocks,
  not a live printer. The vision tests require OpenCV and NumPy and skip
  themselves when those dependencies are unavailable.

## Safety and privacy

- Never command motion, change printer state or offsets, restart services, or
  deploy to a live printer without explicit user approval and a safe printer
  state. Never run these actions during a print.
- VAOC is experimental. Preserve operator approval, limits, state checks,
  journaling and recovery; simulated tests do not establish physical safety.
- Treat printer configuration, snapshot archives and credentials as private.
  Do not commit credentials, private configuration or images without consent.

## Working and validation

- Follow existing component patterns, keep changes focused, and update the
  corresponding guide when behavior or configuration changes.
- Use an existing Python environment containing the Moonraker dependencies:
  `python -m unittest tests.test_uboe_vaoc` runs the VAOC component tests.
  `python -m unittest discover -s tests` runs the suite; inspect skips and use
  an environment with OpenCV and NumPy to exercise vision tests.
- Unit tests do not require printer motion. Report tests run, skips and any
  hardware validation not performed. Obtain permission before live testing.
- Do not commit, push or deploy unless requested. Follow the contribution
  workflow in the README and do not assume a specific PR target branch.
