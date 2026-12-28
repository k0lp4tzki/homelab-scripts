"""Runs the patch script against a fake curl and checks the reported outcome."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "opnsense" / "opnsense-patch.sh"

# $FAKE/done marks that the update has been installed
FAKES = r"""
sleep() { :; }
curl() {
  local url="${*: -1}"
  echo "$url" >> "$FAKE/calls"
  case "$url" in
    */status)
      if [[ -f "$FAKE/done" || "$FW" == none ]]; then
        echo '{"status":"none","last_check":"x","product_version":"26.1.2"}'
      else
        echo "{\"status\":\"$FW\",\"last_check\":\"x\",\"product_version\":\"26.1.1\"}"
      fi ;;
    */update) touch "$FAKE/done"; echo '{"status":"ok"}' ;;
    */upgradestatus) echo "{\"status\":\"done\",\"log\":\"GOT REQUEST TO UPDATE $LOG\"}" ;;
  esac
  echo; echo 200
}
export -f sleep curl
"""
CREDS = 'HOSTS=("192.0.2.1" "192.0.2.2")\n' + "".join(
    f'CRED_192_0_2_{n}_{k}="x"\n' for n in (1, 2) for k in ("KEY", "SECRET"))


@pytest.fixture
def run(tmp_path):
    def _run(creds, fw="none", log=""):
        cred = tmp_path / "cred"
        if creds is not None:
            cred.write_text(creds)
        r = subprocess.run(["bash", "-c", FAKES + 'bash "$0"', str(SCRIPT)], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "FAKE": str(tmp_path), "CRED_FILE": str(cred), "FW": fw, "LOG": log})
        calls = tmp_path / "calls"
        return r, calls.read_text() if calls.exists() else ""
    return _run


@pytest.mark.parametrize("creds", [None, "", 'HOSTS=("192.0.2.1")\n'])
def test_incomplete_config_touches_nothing(run, creds):
    r, calls = run(creds)
    assert r.returncode == 1 and calls == ""


def test_up_to_date(run):
    r, calls = run(CREDS)
    assert r.returncode == 0 and "/update" not in calls


def test_major_upgrade_is_never_installed(run):
    r, calls = run(CREDS, "upgrade")
    assert r.returncode == 0 and "/update" not in calls and "install it manually" in r.stdout


def test_minor_update_is_installed_and_verified(run):
    r, _ = run(CREDS, "update")
    assert r.returncode == 0 and "Version 26.1.1 -> 26.1.2" in r.stdout


def test_failure_stops_before_next_host(run):
    r, calls = run(CREDS, "update", "Partial update failure")
    assert r.returncode == 1 and "192.0.2.2" not in calls
