# OPNsense

Two independent scripts for one or more OPNsense firewalls. Both can report to Discord.

> [!NOTE]
> Both scripts accept the self-signed certificate of the firewall without checking it. Use them only on a trusted management network.

## opnsense-patch.sh

Installs available minor updates unattended, one firewall after another. OPNsense reboots itself if needed; the script waits for it and checks that no updates are left.

- Major upgrades are only logged, never installed.
- If one firewall fails, the remaining ones are not touched.
- Reports start, success and failure to Unraid and, optionally, Discord.

**Requirements:** Bash, `curl`, and an OPNsense API user with the privilege *System: Firmware*.

**Setup**

1. Copy [`opnsense-patch.env.example`](opnsense-patch.env.example) to `/mnt/user/appdata/opnsense-patch/credentials.env`, fill it in and protect it:

   ```bash
   chmod 600 /mnt/user/appdata/opnsense-patch/credentials.env
   ```

2. Add the script in Unraid under *Settings → User Scripts* and schedule it for your maintenance window.

Another location for the config file can be set with `CRED_FILE`.

## opnsense-ha-monitor.py

Runs permanently and watches a cluster of two firewalls that share their addresses with CARP.

The Fritzbox cannot forward ports to a CARP address. After a failover, the forwards would still point to the old firewall. The monitor notices the new master and rewrites them through the Fritzbox API (TR-064).

The Fritzbox only accepts a new forward once the old one is deleted. So that none gets lost, the monitor saves the forwards to a file before it moves them and retries until all of them are in place, even after a restart. The file `opnsense-ha-monitor.pending.json` lies next to the config file and disappears when the move is complete.

Discord messages are sent for events only, each with an all-clear:

| Event | Reported after |
|---|---|
| Failover | 2 equal checks |
| No WAN master | 60 s |
| Both nodes are WAN master (split brain) | 20 s |
| WAN and LAN master on different nodes | 20 s |
| Node unreachable | 120 s |
| Fritzbox update failed | immediately, then only if the error changes |

A heartbeat is sent once a day and can be switched off.

**Requirements:** Python 3.9+, `requests`, `ping`, and root for setting the route to the Fritzbox. The API user needs read access to the CARP status on both nodes.

**Setup:** copy [`opnsense-ha-monitor.env.example`](opnsense-ha-monitor.env.example) to `/boot/config/opnsense-ha-monitor.env` and fill it in. Another location can be set with `OPNSENSE_HA_CONFIG`.

**Usage**

```bash
python3 opnsense-ha-monitor.py --test-discord
```

```bash
python3 opnsense-ha-monitor.py
```

`--test-fritz primary` (or `backup`) rewrites the port forwards once. It changes the Fritzbox for real, so name the node that is currently master.

Messages are in German.
