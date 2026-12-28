"""Moves port forwards on a fake Fritzbox that can refuse single calls."""
import copy

import pytest

PRIMARY, BACKUP = "192.168.178.2", "192.168.178.3"


class FakeFritzbox:
    def __init__(self, mon):
        self.rules = {p: mon.PortMapping(p, p, "TCP", PRIMARY, f"rule {p}", True) for p in (443, 80)}
        self.refuse_add, self.refuse_delete, self.crash_on_add = set(), set(), False

    def list_port_mappings(self):
        return [copy.copy(m) for m in self.rules.values()]

    def delete_port_mapping(self, m):
        if m.external_port in self.refuse_delete:
            raise RuntimeError("delete refused")
        del self.rules[m.external_port]

    def add_port_mapping(self, m):
        if self.crash_on_add:
            raise KeyboardInterrupt
        existing = self.rules.get(m.external_port)
        if m.external_port in self.refuse_add or (existing and existing.internal_client != m.internal_client):
            raise RuntimeError("add refused")
        self.rules[m.external_port] = m

    def targets(self):
        return {port: m.internal_client for port, m in self.rules.items()}


@pytest.fixture
def box(mon, monkeypatch, tmp_path):
    fake = FakeFritzbox(mon)
    monkeypatch.setattr(mon, "FRITZBOX_USER", "u")
    monkeypatch.setattr(mon, "FRITZBOX_PASSWORD", "p")
    monkeypatch.setattr(mon, "FRITZBOX_PENDING_FILE", str(tmp_path / "pending.json"), raising=False)
    monkeypatch.setattr(mon, "ensure_route_to_fritzbox", lambda key: (True, ""))
    monkeypatch.setattr(mon, "ping", lambda *a, **k: True)
    monkeypatch.setattr(mon, "FritzboxTR064", lambda *a: fake)
    fake.pending = tmp_path / "pending.json"
    return fake


def restart(mon):
    """Forget everything that only lives in memory"""
    mon._pending_mappings = None


def test_failover_moves_all_rules_and_leaves_no_file(mon, box):
    assert mon.reapply_fritzbox_port_forwards("backup")[0]
    assert box.targets() == {443: BACKUP, 80: BACKUP}
    assert not box.pending.exists()


@pytest.mark.parametrize("refused", [{443}, {443, 80}])
@pytest.mark.parametrize("restarted", [False, True])
def test_lost_rule_is_restored_on_retry(mon, box, refused, restarted):
    box.refuse_add = refused
    ok, detail = mon.reapply_fritzbox_port_forwards("backup")
    assert not ok and "443/TCP" in detail
    if restarted:
        restart(mon)
    box.refuse_add = set()
    assert mon.reapply_fritzbox_port_forwards("backup")[0]
    assert box.targets() == {443: BACKUP, 80: BACKUP}
    assert box.rules[443].description == "rule 443" and box.rules[443].internal_port == 443
    assert not box.pending.exists()


def test_rule_survives_crash_between_delete_and_add(mon, box):
    box.crash_on_add = True
    with pytest.raises(KeyboardInterrupt):
        mon.reapply_fritzbox_port_forwards("backup")
    restart(mon)
    box.crash_on_add = False
    assert mon.reapply_fritzbox_port_forwards("backup")[0]
    assert box.targets() == {443: BACKUP, 80: BACKUP}


def test_lost_rule_follows_failback(mon, box):
    box.refuse_add = {443}
    mon.reapply_fritzbox_port_forwards("backup")
    box.refuse_add = set()
    assert mon.reapply_fritzbox_port_forwards("primary")[0]
    assert box.targets() == {443: PRIMARY, 80: PRIMARY}


def test_refused_delete_is_reported_and_retried(mon, box):
    box.refuse_delete = {443}
    assert not mon.reapply_fritzbox_port_forwards("backup")[0]
    box.refuse_delete = set()
    assert mon.reapply_fritzbox_port_forwards("backup")[0]
    assert box.targets()[443] == BACKUP


def test_unwritable_or_broken_pending_file_does_not_stop_failover(mon, box, monkeypatch, tmp_path):
    box.pending.write_text("{broken")
    assert mon.reapply_fritzbox_port_forwards("backup")[0]
    restart(mon)
    monkeypatch.setattr(mon, "FRITZBOX_PENDING_FILE", str(tmp_path / "missing" / "pending.json"))
    box.refuse_add = {443}
    mon.reapply_fritzbox_port_forwards("primary")
    box.refuse_add = set()
    assert mon.reapply_fritzbox_port_forwards("primary")[0]
    assert box.targets() == {443: PRIMARY, 80: PRIMARY}


def test_failback_after_partial_failover(mon, box, monkeypatch):
    """The main loop must move rules back even if the move to the backup never completed"""
    masters = iter(["primary"] * 3 + ["backup"] * 3 + ["primary"] * 3)
    seen = []

    def collect():
        master = next(masters, None)
        if master is None:
            raise KeyboardInterrupt
        if master == "backup":
            box.refuse_add = {443}
        elif "backup" in seen and box.refuse_add:
            assert box.targets() == {80: BACKUP}
            box.refuse_add = set()
        seen.append(master)
        cs = mon.ClusterStatus(wan_master=master)
        cs.nodes = {k: mon.NodeStatus(k, "", "", lan_reachable=True) for k in mon.NODES}
        return cs

    monkeypatch.setattr(mon, "collect_status", collect)
    monkeypatch.setattr(mon, "check_config", lambda: None)
    monkeypatch.setattr(mon, "STARTUP_GRACE_SEC", 0)
    monkeypatch.setattr(mon.time, "sleep", lambda s: None)
    mon.main()
    assert box.targets() == {443: PRIMARY, 80: PRIMARY}
