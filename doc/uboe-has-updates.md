# Uboe has updates

Checks configured Git repositories for changes relative to their upstream
branches and offers a Mainsail prompt when updates are available. It requires
the `additional_pre_print_checks` component and Moonraker's `shell_command`
component.

```ini
[uboe_has_updates]
repos:
    /home/example/project-one
    /home/example/project-two
```

Paths may also be comma-separated. Each repository needs a configured Git
upstream and permission to fetch it. From a Klipper macro, invoke
`{ action_call_remote_method("uboe_has_updates") }` to check, or
`{ action_call_remote_method("uboe_update_all") }` to update.

The prompt's `UBOE_UPDATE_ALL` action requires a corresponding Klipper macro
that calls the update remote method; this repository does not supply one.
For each repository the component runs its `update.sh` if present; otherwise
it checks for tracked changes and uses `git pull --ff-only`. A repository's
own update script controls its own behavior. After successful updates, the
component requests a Klipper and Moonraker restart. **Only run updates when
the printer is safe to restart**, never during a print. Check the Moonraker
log if a fetch or update fails.
