# Uboe updates

Checks configured Git repositories for changes relative to their upstream
branches, reports the status in the Klipper console and offers a Mainsail
prompt when updates are available. It requires Moonraker's `shell_command`
component.

```ini
[uboe_updates]
repos:
    /home/example/project-one
    /home/example/project-two
```

Component renamed from `uboe_has_updates`; update the section name in
`moonraker.conf` accordingly. The remote method names are unchanged.

Paths may also be comma-separated. Each repository needs a configured Git
upstream and permission to fetch it. From a Klipper macro, invoke
`{ action_call_remote_method("uboe_has_updates") }` to check, or
`{ action_call_remote_method("uboe_update_all") }` to update.

Every check and update reports its outcome to the console through
`uboe_libs.console`: green when everything is up to date, amber when updates
are available, red when a check or update fails. Each prompt includes a CLOSE
button that emits `action:prompt_end` to dismiss the dialog. `UPDATE ALL`
dismisses the dialog as the update starts (the remote method closes any open
prompt), and the `RESUME`/`CANCEL_PRINT` buttons rely on those Klipper macros
emitting `action:prompt_end` — add that to your `RESUME`/`CANCEL_PRINT`
macros if they do not already do it. The prompt's `UBOE_UPDATE_ALL`
action requires a corresponding Klipper macro that calls the update remote
method; this repository does not supply one. For each repository the component
runs its `update.sh` if present; otherwise it checks for tracked changes and
uses `git pull --ff-only`. A repository's own update script controls its own
behavior. After successful updates, the component requests a Klipper and
Moonraker restart. **Only run updates when the printer is safe to restart**,
never during a print. Check the Moonraker log if a fetch or update fails.
