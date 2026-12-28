import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "opnsense" / "opnsense-ha-monitor.py"
EXAMPLE = SCRIPT.with_name("opnsense-ha-monitor.env.example")


@pytest.fixture
def mon(monkeypatch):
    for line in EXAMPLE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            monkeypatch.setenv(*line.split("=", 1))
    monkeypatch.setenv("OPNSENSE_HA_CONFIG", "/nonexistent")
    spec = importlib.util.spec_from_file_location("ha_monitor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ha_monitor", module)
    spec.loader.exec_module(module)
    return module


def cluster(mon, primary, backup, vip=True):
    """Roles as (WAN, LAN) per node"""
    cs = mon.ClusterStatus(vip_wan_alive=vip)
    for key, (wan, lan) in {"primary": primary, "backup": backup}.items():
        cs.nodes[key] = mon.NodeStatus(key, "", "", wan_carp=wan, lan_carp=lan)
    return cs


@pytest.mark.parametrize("primary, backup, expected", [
    (("MASTER", "MASTER"), ("BACKUP", "BACKUP"), ("primary", "high")),
    (("BACKUP", "BACKUP"), ("MASTER", "MASTER"), ("backup", "high")),
    (("MASTER", "MASTER"), ("MASTER", "BACKUP"), (None, "low")),
    (("UNKNOWN", "BACKUP"), ("UNKNOWN", "MASTER"), ("backup", "medium")),
    (("UNKNOWN", "UNKNOWN"), ("UNKNOWN", "UNKNOWN"), (None, "low")),
])
def test_master_detection(mon, primary, backup, expected):
    assert mon.resolve_wan_master(cluster(mon, primary, backup)) == expected


def test_condition_reports_after_hold_time_and_clears_once(mon):
    c = mon.Condition(10)
    assert [c.update(True, 0), c.update(True, 9), c.update(True, 10), c.update(True, 11)] == [None, None, "start", None]
    assert [c.update(False, 12), c.update(False, 13)] == ["end", None]


def test_short_glitch_is_silent(mon):
    c = mon.Condition(10)
    assert [c.update(True, 0), c.update(False, 5), c.update(True, 6), c.update(True, 15)] == [None] * 4


def test_node_ips_come_from_config(mon):
    assert mon.NODES["backup"]["wan_ip"] == "192.168.178.3"
    assert mon.FRITZBOX_CARP_WAN_IPS == {"192.168.178.2", "192.168.178.3"}


def test_missing_config_aborts():
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=30,
                       env={"PATH": os.environ["PATH"], "OPNSENSE_HA_CONFIG": "/nonexistent"})
    assert r.returncode == 2 and "WAN_CARP_VIP" in r.stderr
