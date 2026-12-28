import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "opnsense" / "opnsense-ha-monitor.py"
EXAMPLE = SCRIPT.with_name("opnsense-ha-monitor.env.example")


@pytest.fixture
def mon(monkeypatch):
    """The HA monitor as a module, configured with the values from the example file"""
    for line in EXAMPLE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            monkeypatch.setenv(*line.split("=", 1))
    monkeypatch.setenv("OPNSENSE_HA_CONFIG", "/nonexistent")
    spec = importlib.util.spec_from_file_location("ha_monitor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ha_monitor", module)
    spec.loader.exec_module(module)
    return module
