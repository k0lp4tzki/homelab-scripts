# homelab-scripts

[![Checks](https://github.com/k0lp4tzki/homelab-scripts/actions/workflows/checks.yml/badge.svg)](https://github.com/k0lp4tzki/homelab-scripts/actions/workflows/checks.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Scripts I use to run my homelab and Oracle databases: OPNsense high availability, ZFS on Unraid, Radarr and Sonarr, Oracle on Linux.

Each script is a single file you can copy to your server. Personal settings live in a separate config file or in environment variables, never in the code.

## Scripts

### [OPNsense](opnsense/)

| Script | What it does |
|---|---|
| [`opnsense-patch.sh`](opnsense/opnsense-patch.sh) | Installs minor updates on one or more firewalls, waits for the reboot and verifies the result |
| [`opnsense-ha-monitor.py`](opnsense/opnsense-ha-monitor.py) | Watches a CARP cluster and moves Fritzbox port forwards to the current master after a failover |

### [ZFS on Unraid](zfs/)

| Script | What it does |
|---|---|
| [`zfs-autosnap.sh`](zfs/zfs-autosnap.sh) | Hourly, daily, weekly and monthly snapshots with retention |
| [`zfs-monitor.sh`](zfs/zfs-monitor.sh) | Health, capacity and scrub monitoring, automatic scrubs and a weekly report |

### [Radarr and Sonarr](arr/)

| Script | What it does |
|---|---|
| [`importarr.py`](arr/importarr.py) | Bulk import of finished downloads that Sonarr or Radarr did not pick up |
| [`sortarr.py`](arr/sortarr.py) | Sorts titles into a kids or default library by age rating |
| [`tomatorr.py`](arr/tomatorr.py) | Suggests movies to delete: never watched, old or badly rated |
| [`radarr-analytics.py`](arr/radarr-analytics.py) | Library report: ratings, genres, quality, storage, duplicates |

### [Oracle](oracle/)

| Script | What it does |
|---|---|
| [`hugepages.sh`](oracle/hugepages.sh) | Checks HugePages, calculates the recommended value and can apply it |
| [`logfinder.sh`](oracle/logfinder.sh) | Shows ASM, database, CRS and listener logs from the ADR homes |
| [`sync-xauthority.sh`](oracle/sync-xauthority.sh) | Makes X11 forwarding work for the `oracle` user |
| [`ansible/`](oracle/ansible/) | Playbooks for an Oracle 19c installation and ESXi snapshots |

### [Docmost](docmost/)

| Script | What it does |
|---|---|
| [`delete-user.sh`](docmost/delete-user.sh) | Deletes a user directly in the database |
| [`list-invites.sh`](docmost/list-invites.sh) | Prints the links of all open invitations |

## Getting started

```bash
git clone https://github.com/k0lp4tzki/homelab-scripts.git
```

Open the README of the folder you need. It lists requirements, configuration and usage. Where a script has a `--dry-run` option, use it first.

Some scripts print their messages in German; the folder READMEs say which ones.

## Development

```bash
pip install -r requirements-dev.txt
shellcheck */*.sh && ruff check . && pytest
```

The tests run without real hardware: ZFS, the OPNsense API and Radarr are replaced by small fakes. The Oracle and Docmost scripts are only linted.

## Disclaimer

These are private projects, provided as is and not affiliated with any employer or vendor. Several were written with the help of AI. Read a script before you run it, and test it outside production first.

Released under the [MIT License](LICENSE). More on my blog: [kolpatzki.de](https://kolpatzki.de)
