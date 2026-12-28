# ZFS on Unraid

Two scripts that work together: one creates snapshots, the other watches the pools. Both send an email only when something changes: a new problem, a problem that is solved, or a reminder that a critical one is still open.

**Requirements:** Bash 4+, ZFS, and a working `sendmail` (on Unraid: *Settings → Notification Settings*).

Status and config are kept under `/boot/extra`, so they survive a reboot. The status is only written when it changes, which spares the USB stick.

Messages are in German.

## zfs-autosnap.sh

Creates snapshots of the datasets you enable and deletes old ones.

- Default retention: 24 hourly, 7 daily, 4 weekly, no monthly snapshots.
- Missed runs are caught up, for example after the server was off.
- Only its own snapshots are deleted (`@hourly-`, `@daily-`, `@weekly-`, `@monthly-`). Snapshots of other tools with the same names would be counted too.
- Above 95 % pool usage it creates no new snapshots but keeps deleting old ones.

**Setup:** copy [`zfs-autosnap.conf.example`](zfs-autosnap.conf.example) to `/boot/extra/zfs-autosnap/zfs-autosnap.conf`, list your datasets, then schedule the script hourly.

| Option | Effect |
|---|---|
| *(none)* | Normal run |
| `--dry-run` | Shows what would happen, changes nothing |
| `--status` | Snapshots and space per dataset, orphaned snapshots |
| `--reset` | Forgets the stored problems |

## zfs-monitor.sh

Checks pool health, capacity, device errors, and the age and result of the last scrub.

- Starts a scrub by itself when the last one is older than 30 days, at night and one pool at a time. `AUTO_SCRUB=no` turns this off.
- Sends a weekly report with pools, scrubs, snapshots, ARC cache and the largest datasets.

**Setup:** copy [`zfs-monitor.conf.example`](zfs-monitor.conf.example) to `/boot/extra/zfs-monitor/zfs-monitor.conf`, enter your pools, then schedule the script hourly.

| Option | Effect |
|---|---|
| *(none)* | Normal run |
| `--report` | Sends the weekly report now |
| `--dry-run` | Sends nothing, starts no scrub, writes emails to `/tmp` as HTML |
| `--reset` | Forgets the stored problems |

For both scripts, another config file can be set with `CONFIG_FILE`.
