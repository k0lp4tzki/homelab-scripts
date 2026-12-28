"""Runs the ZFS scripts against fake zfs/zpool commands (exported bash functions)."""
import os
import subprocess
from pathlib import Path

import pytest

ZFS = Path(__file__).parent.parent / "zfs"

# Snapshots live in $FAKE/snaps as "name<TAB>creation"; sent mails in $FAKE/mail
FAKES = r"""
zfs() {
  case "$1 $*" in
    "snapshot "*) printf '%s\t%s\n' "$2" "$(date +%s)" >> "$FAKE/snaps" ;;
    "destroy "*)  grep -vF "$2"$'\t' "$FAKE/snaps" > "$FAKE/s"; mv "$FAKE/s" "$FAKE/snaps" ;;
    *"-t snapshot"*) grep "^${*: -1}@" "$FAKE/snaps" | sort -t$'\t' -k2n ;;
    "list "*"-o name "*) [[ "${*: -1}" != *missing* ]] ;;
    "get "*) echo 1.00x ;;
    *) echo 0 ;;
  esac
}
zpool() {
  case "$1 $*" in
    "list "*"-o capacity"*) echo "${CAP:-50}%" ;;
    "list "*"-o size"*) printf '10T\t5T\t5T\t%s%%\t3%%\t%s\n' "${CAP:-50}" "${HEALTH:-ONLINE}" ;;
    "list "*) [[ "$*" != *missing* ]] ;;
    "status "*) printf '  scan: scrub repaired 0B in 01:00:00 with 0 errors on %s\nerrors: No known data errors\n' \
                "$(LC_ALL=C date -d "${SCRUB:-3 days ago}")" ;;
    "scrub "*) echo "$2" >> "$FAKE/scrubs" ;;
  esac
}
sendmail() { cat >> "$FAKE/mail"; }
export -f zfs zpool sendmail
"""


@pytest.fixture
def run(tmp_path):
    (tmp_path / "snaps").touch()

    def _run(script, config, *args, **env):
        conf = tmp_path / "conf"
        conf.write_text(config)
        environ = {**os.environ, "FAKE": str(tmp_path), "CONFIG_FILE": str(conf),
                   "STATE_DIR": str(tmp_path / "state"), **env}
        return subprocess.run(["bash", "-c", FAKES + '"$@"', "_", "bash", str(ZFS / script), *args],
                              env=environ, capture_output=True, text=True, timeout=60)
    _run.dir = tmp_path
    return _run


SNAP = 'DATASETS["tank/a"]="TRUE"\nDATASETS["tank/b"]="FALSE"\nEMAIL="me@example.com"\n'
MON = 'POOLS="tank"\nEMAIL="me@example.com"\nAUTO_SCRUB=no\n'


def snaps(run):
    return [line.split("\t")[0] for line in (run.dir / "snaps").read_text().splitlines()]


def mail(run):
    f = run.dir / "mail"
    return f.read_text() if f.exists() else ""


@pytest.mark.parametrize("script", ["zfs-autosnap.sh", "zfs-monitor.sh"])
def test_refuses_to_run_unconfigured(run, script):
    r = run(script, "")
    assert r.returncode == 1 and "konfiguriert" in r.stderr


def test_autosnap_only_enabled_datasets_and_no_mail(run):
    r = run("zfs-autosnap.sh", SNAP)
    assert r.returncode == 0, r.stderr
    assert {s.rsplit("-", 4)[0] for s in snaps(run)} == {"tank/a@hourly", "tank/a@daily", "tank/a@weekly"}
    assert mail(run) == ""
    run("zfs-autosnap.sh", SNAP)
    assert len(snaps(run)) == 3  # nothing due yet


def test_autosnap_retention_keeps_newest_and_foreign_snapshots(run):
    lines = [f"tank/a@hourly-{i:02d}\t{1000 + i}" for i in range(30)] + ["tank/a@manual\t1"]
    (run.dir / "snaps").write_text("\n".join(lines) + "\n")
    run("zfs-autosnap.sh", SNAP)
    hourly = [s for s in snaps(run) if "@hourly-" in s]
    assert len(hourly) == 24
    assert "tank/a@hourly-29" in hourly and "tank/a@hourly-06" not in hourly
    assert "tank/a@manual" in snaps(run)


def test_autosnap_dry_run_changes_nothing(run):
    r = run("zfs-autosnap.sh", SNAP, "--dry-run")
    assert "[dry-run] zfs snapshot" in r.stdout and snaps(run) == []


def test_autosnap_pauses_on_full_pool_and_reports_once(run):
    run("zfs-autosnap.sh", SNAP, CAP="96")
    run("zfs-autosnap.sh", SNAP, CAP="96")
    assert snaps(run) == [] and mail(run).count("Subject:") == 1
    run("zfs-autosnap.sh", SNAP)
    assert mail(run).count("Subject:") == 2  # all clear


def test_monitor_alerts_once_then_all_clear(run):
    quiet = MON + "REPORT_DAY=8\n"
    run("zfs-monitor.sh", quiet)
    assert mail(run) == ""
    run("zfs-monitor.sh", quiet, HEALTH="DEGRADED")
    run("zfs-monitor.sh", quiet, HEALTH="DEGRADED")
    assert mail(run).count("Subject:") == 1 and "DEGRADED" in mail(run)
    run("zfs-monitor.sh", quiet)
    assert mail(run).count("Subject:") == 2


def test_monitor_missing_pool_is_critical(run):
    r = run("zfs-monitor.sh", MON.replace('"tank"', '"tank missing"'), "--report")
    assert "CRIT: missing" in r.stdout


def test_monitor_starts_overdue_scrub(run):
    run("zfs-monitor.sh", MON + 'AUTO_SCRUB=yes\nSCRUB_WINDOW="0-23"\n', SCRUB="60 days ago")
    assert (run.dir / "scrubs").read_text() == "tank\n"
