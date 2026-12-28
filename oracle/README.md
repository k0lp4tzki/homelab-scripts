# Oracle

Helpers for Oracle databases on Linux.

## hugepages.sh

Shows memory and HugePages, and calculates the recommended `vm.nr_hugepages` from the shared memory in use (Oracle Doc ID 401749.1). Start all instances first, otherwise the result is too low.

```bash
./hugepages.sh --recommend-only
```

`--configure` offers to apply the value to the running system and to `/etc/sysconfig/oracle` (SLES), after a backup of that file. It needs `bc` and `sudo`. Recommendations are given for kernels up to 5.x; on newer ones you enter the value yourself.

## logfinder.sh

Shows the last 100 lines of the alert logs, or the latest log, from all ADR homes of the current user. Run it as the `oracle` or `grid` user.

```bash
./logfinder.sh
```

Without a component it opens a menu. Components are `asm`, `database`, `crs`, `listener` and `all`.

| Option | Effect |
|---|---|
| `-g` | Also lists errors, warnings and `ORA-` lines |
| `-z` | Packs the logs into `/tmp/logs_<timestamp>.zip` |

## sync-xauthority.sh

Copies the `.Xauthority` of your login user to `/home/oracle`, so that graphical installers work after switching to `oracle`. Run it as root:

```bash
SOURCE_USER=jane ./sync-xauthority.sh
```

## ansible/

| File | What it does |
|---|---|
| `oracle_19c_install.yml` | Installs the Oracle 19c software including OPatch and a release update. Paths, patch numbers, response file and vault are examples; adapt them first |
| `esxi_snapshot.yml` | Task file: creates an ESXi snapshot if there is none or the oldest one is more than 4 hours old. In the second case **the oldest one is removed**. Needs `vm_name` and `esxi_host` |
