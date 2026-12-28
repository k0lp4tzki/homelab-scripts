#!/usr/bin/env python3
"""
OPNsense HA Monitor v3.5
- CARP-Status via POST /api/diagnostics/interface/getVipStatus (mode[]=carp)
- WAN-Master aus WAN-CARP; Fallback LAN-CARP
- Failover erst nach STABLE_CHECKS gleichen Messungen
- Fritzbox TR-064: Portfreigaben auf die WAN-IP des aktuellen Masters umschreiben
  (die CARP-VIP selbst lässt sich in der Fritzbox nicht als Ziel eintragen)
- Route ins Fritzbox-Netz via OPNsense-LAN-IP (umgeht eine tote LAN-CARP-VIP)
- TR-064 Service-Discovery via tr64desc.xml
- v3.3: parallele Checks, kürzeres Check-Intervall, entspamtes Log
- v3.4: Zugangsdaten nur noch aus Config-Datei/Env (keine Defaults im Code),
  Discord nur noch bei Ereignissen (Failover, Split-Brain, Split-CARP,
  Knoten weg, kein Master, Fritzbox-Fehler) jeweils mit Entwarnung,
  Heartbeat standardmäßig 1x täglich (0 = aus), Fehler in der Hauptschleife
  und fehlgeschlagene Fritzbox-Reapplies werden gedrosselt
- v3.5: Portfreigaben gehen nicht mehr verloren, wenn das Neu-Anlegen scheitert;
  auch einzelne fehlgeschlagene Freigaben werden erneut versucht
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Optional
from xml.sax.saxutils import escape

import requests
import urllib3
from requests.auth import HTTPDigestAuth

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ── Config-Datei ─────────────────────────────────────────────────────────────
# KEY=VALUE pro Zeile, # für Kommentare. Werte aus der echten Umgebung haben
# Vorrang vor der Datei.

CONFIG_FILE = os.getenv("OPNSENSE_HA_CONFIG", "/boot/config/opnsense-ha-monitor.env")


def _load_config_file(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:]
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                    val = val[1:-1]
                os.environ.setdefault(key, val)
        return True
    except FileNotFoundError:
        return False


CONFIG_LOADED = _load_config_file(CONFIG_FILE)


def _env_bool(name: str, default: str) -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


# ── Konfiguration ────────────────────────────────────────────────────────────

DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK", "")
# Heartbeat in Sekunden, 0 = aus. Standard: einmal täglich.
DISCORD_HEARTBEAT_INTERVAL = int(os.getenv("DISCORD_HEARTBEAT_INTERVAL", "86400"))
CHECK_INTERVAL = float(os.getenv("CHECK_INTERVAL", "2"))
STABLE_CHECKS = int(os.getenv("STABLE_CHECKS", "2"))
STARTUP_GRACE_SEC = int(os.getenv("STARTUP_GRACE_SEC", "30"))
API_TIMEOUT = float(os.getenv("API_TIMEOUT", "3"))
# Unveränderter Status wird höchstens alle X Sekunden erneut geloggt
LOG_REPEAT_INTERVAL = int(os.getenv("LOG_REPEAT_INTERVAL", "60"))

# Wie lange ein Zustand anhalten muss, bevor er nach Discord geht
NO_MASTER_ALERT_SEC = int(os.getenv("NO_MASTER_ALERT_SEC", "60"))
NODE_DOWN_ALERT_SEC = int(os.getenv("NODE_DOWN_ALERT_SEC", "120"))
SPLIT_ALERT_SEC = int(os.getenv("SPLIT_ALERT_SEC", "20"))
# Gleicher Monitor-Fehler höchstens alle X Sekunden nach Discord
ERROR_ALERT_INTERVAL = int(os.getenv("ERROR_ALERT_INTERVAL", "3600"))
# Fritzbox-Reapply nach Fehler: Wartezeit verdoppelt sich bis zum Maximum
FRITZBOX_RETRY_MIN = int(os.getenv("FRITZBOX_RETRY_MIN", "30"))
FRITZBOX_RETRY_MAX = int(os.getenv("FRITZBOX_RETRY_MAX", "900"))

OPNSENSE_API_KEY = os.getenv("OPNSENSE_API_KEY", "")
OPNSENSE_API_SECRET = os.getenv("OPNSENSE_API_SECRET", "")

WAN_CARP_VIP = os.getenv("WAN_CARP_VIP", "")
LAN_CARP_VIP = os.getenv("LAN_CARP_VIP", "")
WAN_VHID = int(os.getenv("WAN_VHID", "1"))
LAN_VHID = int(os.getenv("LAN_VHID", "2"))

NODES = {
    "primary": {
        "name": "PRIMARY",
        "hostname": os.getenv("PRIMARY_HOSTNAME", "primary"),
        "lan_ip": os.getenv("PRIMARY_LAN_IP", ""),
        "wan_ip": os.getenv("PRIMARY_WAN_IP", ""),
    },
    "backup": {
        "name": "BACKUP",
        "hostname": os.getenv("BACKUP_HOSTNAME", "backup"),
        "lan_ip": os.getenv("BACKUP_LAN_IP", ""),
        "wan_ip": os.getenv("BACKUP_WAN_IP", ""),
    },
}

# Fritzbox TR-064 — WAN-Failover: Freigaben auf aktuelle OPNsense-WAN-IP
# (CARP-VIP ist in der Fritzbox nicht zuweisbar → explizites Umschreiben nötig)
FRITZBOX_ENABLED = _env_bool("FRITZBOX_ENABLED", "true")
FRITZBOX_HOST = os.getenv("FRITZBOX_HOST", "192.168.178.1")
FRITZBOX_USER = os.getenv("FRITZBOX_USER", "")
FRITZBOX_PASSWORD = os.getenv("FRITZBOX_PASSWORD", "")
FRITZBOX_PORTS = tuple(
    int(p.strip())
    for p in os.getenv("FRITZBOX_PORTS", "443,80").split(",")
    if p.strip().isdigit()
)
FRITZBOX_CARP_WAN_IPS = frozenset(
    ip.strip()
    for ip in os.getenv("FRITZBOX_CARP_WAN_IPS", ",".join(n["wan_ip"] for n in NODES.values())).split(",")
    if ip.strip()
)
# Merkt sich Portfreigaben, die gerade umziehen (siehe reapply_fritzbox_port_forwards)
FRITZBOX_PENDING_FILE = os.getenv(
    "FRITZBOX_PENDING_FILE",
    os.path.join(os.path.dirname(CONFIG_FILE), "opnsense-ha-monitor.pending.json"),
)
FRITZBOX_ROUTE_ENABLED = _env_bool("FRITZBOX_ROUTE_ENABLED", "true")
FRITZBOX_WAN_CIDR = os.getenv("FRITZBOX_WAN_CIDR", "192.168.178.0/24")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# ── Gedrosseltes Logging ───────────────────────────────────────────────────────
# Gleiche Meldung wird höchstens alle LOG_REPEAT_INTERVAL Sekunden wiederholt;
# bei geändertem Inhalt wird sofort geloggt.

_log_throttle: dict[str, tuple[str, float]] = {}


def log_throttled(key: str, msg: str, level: int = logging.INFO) -> None:
    now = time.time()
    last = _log_throttle.get(key)
    if last and last[0] == msg and (now - last[1]) < LOG_REPEAT_INTERVAL:
        return
    logger.log(level, "%s", msg)
    _log_throttle[key] = (msg, now)


# ── Ereignis-Zustände ─────────────────────────────────────────────────────────


class Condition:
    """
    Meldet einen Zustand erst, wenn er hold_sec lang anhält ("start"),
    und genau einmal, wenn er danach wieder verschwindet ("end").
    Kurze Aussetzer (z. B. während eines Failovers) lösen so nichts aus.
    """

    def __init__(self, hold_sec: float) -> None:
        self.hold_sec = hold_sec
        self.since: Optional[float] = None
        self.reported = False

    def update(self, active: bool, now: float) -> Optional[str]:
        if active:
            if self.since is None:
                self.since = now
            if not self.reported and now - self.since >= self.hold_sec:
                self.reported = True
                return "start"
            return None
        self.since = None
        if self.reported:
            self.reported = False
            return "end"
        return None


# ── Modelle ────────────────────────────────────────────────────────────────────


@dataclass
class PortMapping:
    external_port: int
    internal_port: int
    protocol: str
    internal_client: str
    description: str
    enabled: bool
    remote_host: str = ""


@dataclass
class NodeStatus:
    name: str
    lan_ip: str
    wan_ip: str
    lan_reachable: bool = False
    wan_ping: bool = False
    wan_carp: str = "UNKNOWN"
    lan_carp: str = "UNKNOWN"
    api_ok: bool = False


@dataclass
class ClusterStatus:
    nodes: dict[str, NodeStatus] = field(default_factory=dict)
    vip_wan_alive: bool = False
    vip_lan_alive: bool = False
    wan_master: Optional[str] = None
    confidence: str = "low"

    @property
    def split_brain(self) -> bool:
        return sum(1 for n in self.nodes.values() if n.wan_carp == "MASTER") > 1

    def summary(self) -> str:
        lines = []
        for n in self.nodes.values():
            wan_ping = "ping✓" if n.wan_ping else "ping—"
            reach = f"LAN={'✓' if n.lan_reachable else '✗'} WAN({wan_ping})"
            lines.append(f"{n.name}: {reach} | WAN={n.wan_carp} LAN={n.lan_carp}")
        master = (self.wan_master or "unbekannt").upper()
        conf = self.confidence
        vip = f"VIP {WAN_CARP_VIP}={'✓' if self.vip_wan_alive else '✗'}"
        return f"Master WAN: {master} ({conf}) | {vip}\n" + "\n".join(lines)


# ── Discord / Ping / API ───────────────────────────────────────────────────────


def send_discord(msg: str) -> None:
    if not DISCORD_WEBHOOK:
        logger.info("Discord (kein Webhook konfiguriert): %s", msg.splitlines()[0])
        return
    try:
        requests.post(DISCORD_WEBHOOK, json={"content": msg[:2000]}, timeout=5)
    except Exception as e:
        logger.warning("Discord: %s", e)


def ping(host: str, timeout_sec: int = 1) -> bool:
    try:
        r = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_sec), host],
            capture_output=True,
            timeout=timeout_sec + 2,
        )
        return r.returncode == 0
    except Exception:
        return False


def api_get(lan_ip: str, path: str) -> Optional[Any]:
    try:
        r = requests.get(
            f"https://{lan_ip}{path}",
            auth=(OPNSENSE_API_KEY, OPNSENSE_API_SECRET),
            timeout=API_TIMEOUT,
            verify=False,
        )
        if r.status_code == 200:
            return r.json()
        logger.debug("API GET %s %s → HTTP %s", lan_ip, path, r.status_code)
    except Exception as e:
        logger.debug("API GET %s %s: %s", lan_ip, path, e)
    return None


def api_post(lan_ip: str, path: str, data: Optional[dict[str, str]] = None) -> Optional[Any]:
    try:
        r = requests.post(
            f"https://{lan_ip}{path}",
            auth=(OPNSENSE_API_KEY, OPNSENSE_API_SECRET),
            data=data or {},
            timeout=API_TIMEOUT,
            verify=False,
        )
        if r.status_code == 200:
            return r.json()
        logger.debug("API POST %s %s → HTTP %s", lan_ip, path, r.status_code)
    except Exception as e:
        logger.debug("API POST %s %s: %s", lan_ip, path, e)
    return None


def _role_from_text(text: str) -> Optional[str]:
    t = text.upper()
    if "MASTER" in t:
        return "MASTER"
    if "BACKUP" in t:
        return "BACKUP"
    return None


def find_carp_vhid(obj: Any, vhid: int, depth: int = 0) -> Optional[str]:
    if depth > 12 or obj is None:
        return None

    if isinstance(obj, dict):
        keys_lower = {str(k).lower(): k for k in obj.keys()}
        vhid_val = None
        for cand in ("vhid", "vhid_id", "id"):
            if cand in keys_lower:
                try:
                    vhid_val = int(obj[keys_lower[cand]])
                except (TypeError, ValueError):
                    pass

        if vhid_val == vhid:
            for cand in ("status", "role", "mode", "carp", "state", "type"):
                if cand in keys_lower:
                    role = _role_from_text(str(obj[keys_lower[cand]]))
                    if role:
                        return role
            for v in obj.values():
                if isinstance(v, str):
                    role = _role_from_text(v)
                    if role:
                        return role

        for v in obj.values():
            role = find_carp_vhid(v, vhid, depth + 1)
            if role:
                return role

    elif isinstance(obj, list):
        for item in obj:
            role = find_carp_vhid(item, vhid, depth + 1)
            if role:
                return role

    return None


def fetch_carp_vip_roles(lan_ip: str) -> dict[int, str]:
    """
    CARP-Rollen via offiziellem OPNsense-Endpoint (POST getVipStatus).
    GET getInterfaceConfig liefert auf aktuellen Versionen oft kein MASTER/BACKUP.
    """
    payload = {"mode[]": "carp"}
    endpoints = (
        "/api/diagnostics/interface/getVipStatus",
        "/api/diagnostics/interface/get_vip_status",
    )
    roles: dict[int, str] = {}

    for path in endpoints:
        data = api_post(lan_ip, path, payload)
        if not data:
            continue
        rows = data.get("rows") or data.get("items") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                vhid = int(row.get("vhid") or row.get("VHID") or 0)
            except (TypeError, ValueError):
                continue
            if not vhid:
                continue
            status = str(row.get("status") or row.get("status_txt") or "")
            role = _role_from_text(status)
            if role:
                roles[vhid] = role
        if roles:
            return roles

    # Fallback: ältere API / andere JSON-Struktur
    for path in (
        "/api/diagnostics/interface/getInterfaceConfig/wan",
        "/api/diagnostics/interface/getInterfaceConfig",
        "/api/diagnostics/interface/searchInterface",
    ):
        data = api_get(lan_ip, path)
        if data is None:
            continue
        for vhid in (WAN_VHID, LAN_VHID):
            if vhid in roles:
                continue
            role = find_carp_vhid(data, vhid)
            if role:
                roles[vhid] = role

    # Kein Log hier — der Aufrufer (check_node) meldet fehlenden MASTER-Status
    # gedrosselt mit Knoten-Kontext statt jede Runde eine WARNING zu spammen.
    return roles


def check_node(cfg: dict) -> NodeStatus:
    ns = NodeStatus(name=cfg["name"], lan_ip=cfg["lan_ip"], wan_ip=cfg["wan_ip"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_lan = pool.submit(ping, cfg["lan_ip"])
        f_wan = pool.submit(ping, cfg["wan_ip"])
        ns.lan_reachable = f_lan.result()
        ns.wan_ping = f_wan.result()

    if not ns.lan_reachable:
        return ns

    carp_roles = fetch_carp_vip_roles(cfg["lan_ip"])
    ns.wan_carp = carp_roles.get(WAN_VHID, "UNKNOWN")
    ns.lan_carp = carp_roles.get(LAN_VHID, "UNKNOWN")
    ns.api_ok = ns.wan_carp != "UNKNOWN" or ns.lan_carp != "UNKNOWN"

    if not ns.api_ok:
        # CARP deaktiviert (Maintenance) oder API liefert keine VIP-Rows —
        # normal während Failover, daher INFO und gedrosselt statt WARNING-Spam
        log_throttled(
            f"nomaster-{cfg['lan_ip']}",
            f"{cfg['wan_ip']} / {cfg.get('hostname', cfg['name'])} ({cfg['name']}) "
            f"hat aktuell keinen MASTER-Status (CARP inaktiv oder Status nicht lesbar)",
        )
    return ns


def collect_status() -> ClusterStatus:
    cs = ClusterStatus()
    with ThreadPoolExecutor(max_workers=4) as pool:
        node_futures = {key: pool.submit(check_node, cfg) for key, cfg in NODES.items()}
        f_vip_wan = pool.submit(ping, WAN_CARP_VIP)
        f_vip_lan = pool.submit(ping, LAN_CARP_VIP)
        for key, fut in node_futures.items():
            cs.nodes[key] = fut.result()
        cs.vip_wan_alive = f_vip_wan.result()
        cs.vip_lan_alive = f_vip_lan.result()
    cs.wan_master, cs.confidence = resolve_wan_master(cs)
    return cs


def resolve_wan_master(cs: ClusterStatus) -> tuple[Optional[str], str]:
    wan_masters = [k for k, n in cs.nodes.items() if n.wan_carp == "MASTER"]
    wan_backups = [k for k, n in cs.nodes.items() if n.wan_carp == "BACKUP"]

    if len(wan_masters) == 1 and len(wan_backups) <= 1:
        return wan_masters[0], "high"

    if len(wan_masters) > 1:
        # Meldung übernimmt main() gedrosselt bzw. als Discord-Ereignis
        return None, "low"

    lan_masters = [k for k, n in cs.nodes.items() if n.lan_carp == "MASTER"]
    lan_backups = [k for k, n in cs.nodes.items() if n.lan_carp == "BACKUP"]

    if len(lan_masters) == 1 and len(lan_backups) == 1:
        return lan_masters[0], "medium"

    if len(lan_masters) == 1 and cs.vip_wan_alive:
        return lan_masters[0], "medium"

    return None, "low"


# ── Fritzbox TR-064 ───────────────────────────────────────────────────────────


def ensure_route_to_fritzbox(master_key: str) -> tuple[bool, str]:
    """
    Fritzbox-Netz vom LAN aus über die physische OPNsense-IP erreichen.
    Nötig wenn die LAN-CARP-VIP beim Failover nicht übernimmt (LAN=BACKUP).
    """
    if not FRITZBOX_ROUTE_ENABLED:
        return True, "Route-Skip deaktiviert"

    gw = NODES[master_key]["lan_ip"]
    try:
        r = subprocess.run(
            ["ip", "route", "replace", FRITZBOX_WAN_CIDR, "via", gw],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            return True, f"{FRITZBOX_WAN_CIDR} via {gw}"
        probe = subprocess.run(
            ["ip", "route", "get", FRITZBOX_HOST],
            capture_output=True,
            text=True,
            timeout=5,
        )
        detail = (r.stderr or r.stdout or probe.stdout or "").strip()
        return False, f"ip route replace fehlgeschlagen (rc={r.returncode}): {detail}"
    except FileNotFoundError:
        return False, "`ip` nicht gefunden — Route manuell setzen"
    except Exception as e:
        return False, str(e)


def discover_tr064_wan_services(host: str, auth: HTTPDigestAuth) -> list[tuple[str, str]]:
    """WAN-Services aus tr64desc.xml; Fallback auf bekannte Pfade."""
    found: list[tuple[str, str]] = []
    try:
        r = requests.get(
            f"http://{host}:49000/tr64desc.xml",
            auth=auth,
            timeout=10,
        )
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for svc in root.iter():
            if not svc.tag.endswith("service"):
                continue
            service_type = ""
            control_path = ""
            for child in svc:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag == "serviceType" and child.text:
                    service_type = child.text.strip()
                elif tag == "controlURL" and child.text:
                    control_path = child.text.strip().strip("/")
            if not service_type or not control_path:
                continue
            if "WANIPConnection" not in service_type and "WANPPPConnection" not in service_type:
                continue
            urn = service_type
            if urn.startswith("urn:dslforum-org:service:"):
                urn = urn.split("urn:dslforum-org:service:", 1)[1]
            if control_path.startswith("upnp/control/"):
                control_path = control_path.split("upnp/control/", 1)[1]
            found.append((urn, control_path))
    except Exception as e:
        logger.debug("tr64desc.xml: %s", e)

    if found:
        return found

    return [
        ("WANIPConnection:1", "wanipconnection1"),
        ("WANIPConnection:1", "wanipc"),
        ("WANPPPConnection:1", "wanpppconnection1"),
        ("WANPPPConnection:1", "wanpppoeconnection1"),
    ]


class FritzboxTR064:
    """AVM Fritzbox TR-064 — Portfreigaben lesen und re-applien."""

    def __init__(self, host: str, user: str, password: str) -> None:
        self.host = host
        self.auth = HTTPDigestAuth(user, password)
        self._service: Optional[tuple[str, str]] = None
        self._last_response_root: Optional[ET.Element] = None
        self._last_error: str = ""

    def _soap(self, urn: str, path: str, action: str, **params: Any) -> Optional[str]:
        args = "".join(
            f"<New{key}>{escape(str(value))}</New{key}>"
            for key, value in params.items()
        )
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:{action} xmlns:u="urn:dslforum-org:service:{urn}">
      {args}
    </u:{action}>
  </s:Body>
</s:Envelope>"""
        url = f"http://{self.host}:49000/upnp/control/{path}"
        r = requests.post(
            url,
            data=body.encode("utf-8"),
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": f'urn:dslforum-org:service:{urn}#{action}',
            },
            auth=self.auth,
            timeout=15,
        )
        r.raise_for_status()
        self._last_response_root = ET.fromstring(r.content)
        for elem in self._last_response_root.iter():
            if elem.tag.endswith("errorCode"):
                code = (elem.text or "").strip()
                if code and code != "0":
                    desc = ""
                    for d in self._last_response_root.iter():
                        if d.tag.endswith("errorDescription"):
                            desc = (d.text or "").strip()
                            break
                    raise RuntimeError(f"TR-064 {action} Fehler {code}: {desc}")
        if not params:
            for elem in self._last_response_root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag.startswith("New") and elem.text is not None:
                    return elem.text.strip()
        return "OK"

    def _detect_service(self) -> tuple[str, str]:
        if self._service:
            return self._service

        errors: list[str] = []
        candidates = discover_tr064_wan_services(self.host, self.auth)
        for urn, path in candidates:
            try:
                if self._soap(urn, path, "GetPortMappingNumberOfEntries") is not None:
                    self._service = (urn, path)
                    logger.info("Fritzbox TR-064 Service: %s (%s)", urn, path)
                    return self._service
            except Exception as e:
                msg = f"{urn}/{path}: {e}"
                errors.append(msg)
                logger.debug("TR-064 Service-Test fehlgeschlagen: %s", msg)

        self._last_error = "; ".join(errors[-3:])
        hint = (
            f"Host {self.host}:49000 nicht erreichbar oder TR-064 deaktiviert. "
            f"Route prüfen: ip route get {self.host}"
        )
        if errors and "Connection" not in errors[-1] and "refused" not in errors[-1].lower():
            hint = self._last_error or hint
        raise RuntimeError(f"Kein WAN TR-064 Service ({hint})")

    def _action(self, action: str, **params: Any) -> Optional[str]:
        urn, path = self._detect_service()
        return self._soap(urn, path, action, **params)

    @staticmethod
    def _parse_bool(value: str) -> bool:
        return value.strip() in ("1", "true", "True")

    def list_port_mappings(self) -> list[PortMapping]:
        count_raw = self._action("GetPortMappingNumberOfEntries")
        if not count_raw:
            return []
        mappings: list[PortMapping] = []
        for idx in range(int(count_raw)):
            self._action("GetGenericPortMappingEntry", PortMappingIndex=idx)
            root = self._last_response_root
            if root is None:
                continue
            fields: dict[str, str] = {}
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag.startswith("New") and elem.text is not None:
                    fields[tag] = elem.text.strip()
            if not fields:
                continue
            try:
                mappings.append(
                    PortMapping(
                        external_port=int(fields.get("NewExternalPort", "0")),
                        internal_port=int(fields.get("NewInternalPort", "0")),
                        protocol=fields.get("NewProtocol", "TCP").upper(),
                        internal_client=fields.get("NewInternalClient", ""),
                        description=fields.get("NewPortMappingDescription", ""),
                        enabled=self._parse_bool(fields.get("NewEnabled", "1")),
                        remote_host=fields.get("NewRemoteHost", ""),
                    )
                )
            except ValueError:
                continue
        return mappings

    def add_port_mapping(self, mapping: PortMapping) -> None:
        self._action(
            "AddPortMapping",
            RemoteHost=mapping.remote_host or "",
            ExternalPort=mapping.external_port,
            Protocol=mapping.protocol,
            InternalPort=mapping.internal_port,
            InternalClient=mapping.internal_client,
            Enabled=1 if mapping.enabled else 0,
            PortMappingDescription=mapping.description or f"port-{mapping.external_port}",
            LeaseDuration=0,
        )

    def delete_port_mapping(self, mapping: PortMapping) -> None:
        self._action(
            "DeletePortMapping",
            RemoteHost=mapping.remote_host or "",
            ExternalPort=mapping.external_port,
            Protocol=mapping.protocol,
        )


def _is_carp_mapping(mapping: PortMapping) -> bool:
    if mapping.internal_client in FRITZBOX_CARP_WAN_IPS:
        return True
    if FRITZBOX_PORTS and mapping.external_port in FRITZBOX_PORTS:
        return True
    return False


def _mapping_key(mapping: PortMapping) -> tuple[int, str, str]:
    return mapping.external_port, mapping.protocol, mapping.remote_host


# Freigaben, deren Umzug begonnen hat und noch nicht bestätigt ist; None = noch nicht geladen
_pending_mappings: Optional[dict[tuple[int, str, str], PortMapping]] = None


def _load_pending() -> dict[tuple[int, str, str], PortMapping]:
    global _pending_mappings
    if _pending_mappings is None:
        _pending_mappings = {}
        try:
            with open(FRITZBOX_PENDING_FILE, encoding="utf-8") as fh:
                loaded = [PortMapping(**entry) for entry in json.load(fh)]
            _pending_mappings = {_mapping_key(m): m for m in loaded}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as e:
            logger.error("%s nicht lesbar, wird ignoriert: %s", FRITZBOX_PENDING_FILE, e)
    return _pending_mappings


def _save_pending() -> None:
    """Fehler beim Schreiben halten den Failover nicht auf, der Stand bleibt im Speicher."""
    tmp = f"{FRITZBOX_PENDING_FILE}.tmp"
    try:
        if not _pending_mappings:
            if os.path.exists(FRITZBOX_PENDING_FILE):
                os.remove(FRITZBOX_PENDING_FILE)
            return
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump([asdict(m) for m in _pending_mappings.values()], fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, FRITZBOX_PENDING_FILE)
    except OSError as e:
        logger.error("%s nicht schreibbar: %s", FRITZBOX_PENDING_FILE, e)


def reapply_fritzbox_port_forwards(master_key: str) -> tuple[bool, str]:
    """
    Portfreigaben auf die WAN-IP des aktuellen Masters umschreiben.
    Entspricht manuellem Neu-Anlegen + „Übernehmen“ in der Fritzbox-UI.

    Die alte Freigabe muss gelöscht werden, bevor die neue angelegt werden kann.
    Damit sie dabei nicht verloren geht, wird sie vorher in FRITZBOX_PENDING_FILE
    gesichert und erst entfernt, wenn die neue angelegt ist. Der nächste Versuch
    legt sie von dort wieder an, auch nach einem Neustart.

    Erfolg nur, wenn alle Freigaben umgezogen sind, sonst versucht es main() erneut.
    """
    if not FRITZBOX_ENABLED:
        return True, "Fritzbox-Reapply deaktiviert"

    if not FRITZBOX_USER or not FRITZBOX_PASSWORD:
        return False, "FRITZBOX_USER / FRITZBOX_PASSWORD fehlen"

    route_ok, route_msg = ensure_route_to_fritzbox(master_key)
    if not route_ok:
        return False, f"Route zur Fritzbox: {route_msg}"
    logger.info("Fritzbox-Route gesetzt: %s", route_msg)

    if not ping(FRITZBOX_HOST, timeout_sec=2):
        return (
            False,
            f"Fritzbox {FRITZBOX_HOST} nicht erreichbar nach Route via "
            f"{NODES[master_key]['lan_ip']} — LAN-CARP ({LAN_CARP_VIP}) prüfen",
        )

    target_ip = NODES[master_key]["wan_ip"]
    fb = FritzboxTR064(FRITZBOX_HOST, FRITZBOX_USER, FRITZBOX_PASSWORD)
    try:
        mappings = [m for m in fb.list_port_mappings() if _is_carp_mapping(m)]
    except Exception as e:
        return False, f"TR-064 Fehler: {e}"

    # Freigaben, die ein früherer Versuch gelöscht, aber nicht neu angelegt hat
    pending = _load_pending()
    present = {_mapping_key(m) for m in mappings}
    mappings += [m for key, m in pending.items() if key not in present]

    if not mappings:
        return False, f"Keine CARP-Portfreigaben auf {FRITZBOX_HOST} gefunden"

    if FRITZBOX_PORTS:
        mappings = [m for m in mappings if m.external_port in FRITZBOX_PORTS]

    moving = {_mapping_key(m): m for m in mappings if m.internal_client != target_ip}
    if moving:
        pending.update(moving)
        _save_pending()

    refreshed: list[str] = []
    errors: list[str] = []

    for old in mappings:
        new_mapping = PortMapping(
            external_port=old.external_port,
            internal_port=old.internal_port,
            protocol=old.protocol,
            internal_client=target_ip,
            description=old.description,
            enabled=True,
            remote_host=old.remote_host,
        )

        try:
            if old.internal_client != target_ip and _mapping_key(old) in present:
                try:
                    fb.delete_port_mapping(old)
                    logger.info(
                        "Alte Portfreigabe entfernt: %s/%s → %s",
                        old.external_port,
                        old.protocol,
                        old.internal_client,
                    )
                except Exception as e:
                    logger.warning(
                        "Löschen %s/%s → %s fehlgeschlagen (fortfahren): %s",
                        old.external_port,
                        old.protocol,
                        old.internal_client,
                        e,
                    )

            # Immer AddPortMapping — auch bei gleicher IP (Fritzbox-Cache-Refresh)
            fb.add_port_mapping(new_mapping)
            pending.pop(_mapping_key(old), None)
            refreshed.append(f"{old.external_port}/{old.protocol}→{target_ip}:{old.internal_port}")
            logger.info(
                "Portfreigabe re-applied: %s %s → %s:%s",
                old.protocol,
                old.external_port,
                target_ip,
                old.internal_port,
            )
        except Exception as e:
            errors.append(f"{old.external_port}/{old.protocol}: {e}")
            logger.error("Reapply fehlgeschlagen für %s: %s", old.external_port, e)

    _save_pending()
    msg = f"{len(refreshed)} Regel(n) → {target_ip}: " + ", ".join(refreshed)
    if errors:
        return False, f"{len(errors)} Regel(n) nicht umgezogen: {'; '.join(errors)} | {msg}"
    return True, msg


# ── Main loop ──────────────────────────────────────────────────────────────────


def check_config() -> None:
    if CONFIG_LOADED:
        logger.info("Config geladen: %s", CONFIG_FILE)
    else:
        logger.warning("Config-Datei %s nicht gefunden, nur Umgebungsvariablen", CONFIG_FILE)
    required = {
        "OPNSENSE_API_KEY": OPNSENSE_API_KEY,
        "OPNSENSE_API_SECRET": OPNSENSE_API_SECRET,
        "WAN_CARP_VIP": WAN_CARP_VIP,
        "LAN_CARP_VIP": LAN_CARP_VIP,
        "PRIMARY_LAN_IP": NODES["primary"]["lan_ip"],
        "PRIMARY_WAN_IP": NODES["primary"]["wan_ip"],
        "BACKUP_LAN_IP": NODES["backup"]["lan_ip"],
        "BACKUP_WAN_IP": NODES["backup"]["wan_ip"],
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        logger.error("Pflichtangaben fehlen: %s — Abbruch", ", ".join(missing))
        sys.exit(2)
    if not DISCORD_WEBHOOK:
        logger.warning("DISCORD_WEBHOOK nicht gesetzt — Ereignisse werden nur geloggt")


def main() -> None:
    logger.info("=" * 60)
    logger.info(" OPNsense HA Monitor v3.5 (ereignisbasiertes Discord)")
    logger.info("=" * 60)
    check_config()
    logger.info(
        "Check-Intervall: %ss | Stable-Checks: %s | Log-Wiederholung: %ss | Heartbeat: %s",
        CHECK_INTERVAL,
        STABLE_CHECKS,
        LOG_REPEAT_INTERVAL,
        f"{DISCORD_HEARTBEAT_INTERVAL}s" if DISCORD_HEARTBEAT_INTERVAL > 0 else "aus",
    )
    if FRITZBOX_ENABLED:
        cred_ok = bool(FRITZBOX_USER and FRITZBOX_PASSWORD)
        logger.info(
            "Fritzbox-Reapply: %s | Ports: %s | Ziel-IPs: %s | Credentials: %s",
            FRITZBOX_HOST,
            FRITZBOX_PORTS,
            ", ".join(sorted(FRITZBOX_CARP_WAN_IPS)),
            "OK" if cred_ok else "FEHLEN (FRITZBOX_USER/PASSWORD setzen!)",
        )

    started_at = time.time()
    confirmed_master: Optional[str] = None
    pending_master: Optional[str] = None
    pending_count = 0
    announced_ready = False
    last_heartbeat = started_at
    failovers_since_heartbeat = 0

    fritzbox_applied_for: Optional[str] = None
    fritz_retry_at = 0.0
    fritz_retry_delay = FRITZBOX_RETRY_MIN
    fritz_last_error: Optional[str] = None

    error_active = False
    error_last_text: Optional[str] = None
    error_last_sent = 0.0

    cond_no_master = Condition(NO_MASTER_ALERT_SEC)
    cond_split_brain = Condition(SPLIT_ALERT_SEC)
    cond_split_carp = Condition(SPLIT_ALERT_SEC)
    cond_node_down = {key: Condition(NODE_DOWN_ALERT_SEC) for key in NODES}

    while True:
        try:
            curr = collect_status()
            # Nur bei Statusänderung sofort loggen, unverändert max. alle
            # LOG_REPEAT_INTERVAL Sekunden wiederholen
            log_throttled("status", curr.summary().replace("\n", " | "))

            now = time.time()
            in_grace = (now - started_at) < STARTUP_GRACE_SEC

            if error_active:
                send_discord("✅ **Monitor läuft wieder** (vorheriger Fehler behoben)")
                error_active = False
                error_last_text = None

            candidate = curr.wan_master
            if candidate == pending_master:
                pending_count += 1
            else:
                pending_master = candidate
                pending_count = 1

            stable = pending_count >= STABLE_CHECKS and candidate is not None

            active = curr.nodes.get(candidate) if candidate else None
            split_carp = bool(active and active.wan_carp == "MASTER" and active.lan_carp == "BACKUP")
            if split_carp:
                log_throttled(
                    "split-carp",
                    f"SPLIT-CARP {active.name}: WAN=MASTER aber LAN=BACKUP — "
                    f"{LAN_CARP_VIP} fällt aus, Clients verlieren Gateway!",
                    level=logging.WARNING,
                )
            if curr.split_brain:
                log_throttled("split-brain", "Split-Brain WAN: mehrere MASTER!", level=logging.WARNING)

            # ── Ereignisse (erst nach Haltezeit melden, Entwarnung genau einmal)
            if not in_grace:
                summary_block = f"```\n{curr.summary()}\n```"
                ev = cond_no_master.update(candidate is None, now)
                if ev == "start":
                    send_discord(f"🔴 **Kein WAN-Master** seit {NO_MASTER_ALERT_SEC}s erkennbar\n{summary_block}")
                elif ev == "end":
                    send_discord(f"✅ **WAN-Master wieder da**: {candidate.upper()}")

                ev = cond_split_brain.update(curr.split_brain, now)
                if ev == "start":
                    send_discord(f"🔴 **Split-Brain WAN**: beide Knoten sind MASTER\n{summary_block}")
                elif ev == "end":
                    send_discord("✅ **Split-Brain behoben**")

                ev = cond_split_carp.update(split_carp, now)
                if ev == "start":
                    send_discord(
                        f"🟠 **Split-CARP** {active.name}: WAN=MASTER, LAN=BACKUP — "
                        f"{LAN_CARP_VIP} nicht erreichbar, Clients ohne Gateway\n{summary_block}"
                    )
                elif ev == "end":
                    send_discord("✅ **Split-CARP behoben**")

                for key, cond in cond_node_down.items():
                    node = curr.nodes[key]
                    ev = cond.update(not node.lan_reachable, now)
                    if ev == "start":
                        send_discord(
                            f"🟠 **{node.name} nicht erreichbar** ({node.lan_ip}) seit "
                            f"{NODE_DOWN_ALERT_SEC}s — keine Redundanz"
                        )
                    elif ev == "end":
                        send_discord(f"✅ **{node.name} wieder erreichbar** ({node.lan_ip})")

            # ── Master-Wechsel
            if stable and candidate != confirmed_master:
                prev = confirmed_master
                if prev is not None and not in_grace:
                    send_discord(
                        f"🔄 **FAILOVER WAN**: {prev.upper()} → {candidate.upper()}\n"
                        f"```\n{curr.summary()}\n```"
                    )
                    failovers_since_heartbeat += 1
                    # Neuer Master: Fritzbox sofort versuchen, Backoff zurücksetzen
                    fritz_retry_at = 0.0
                    fritz_retry_delay = FRITZBOX_RETRY_MIN
                confirmed_master = candidate

            if stable and not in_grace and not announced_ready and confirmed_master:
                send_discord(f"🟢 **HA-Monitor gestartet** (Master: {confirmed_master.upper()})\n```\n{curr.summary()}\n```")
                announced_ready = True

            # ── Fritzbox-Reapply bei jedem stabilen Master-Wechsel ODER erstem Start
            if (
                stable
                and not in_grace
                and candidate is not None
                and fritzbox_applied_for != candidate
                and now >= fritz_retry_at
            ):
                is_startup = fritzbox_applied_for is None
                logger.info(
                    "Fritzbox-Reapply starten: %s → %s (%s)",
                    fritzbox_applied_for or "nie",
                    candidate,
                    NODES[candidate]["wan_ip"],
                )
                ok, detail = reapply_fritzbox_port_forwards(candidate)
                if ok:
                    logger.info("Fritzbox-Reapply OK: %s", detail)
                    # Beim Start reicht das Log; Discord nur nach Failover oder nach vorherigem Fehler
                    if fritz_last_error:
                        send_discord(f"✅ **Fritzbox-Reapply jetzt erfolgreich** → `{NODES[candidate]['wan_ip']}`\n{detail}")
                    elif not is_startup:
                        send_discord(f"📡 **Fritzbox-Reapply** → `{NODES[candidate]['wan_ip']}`\n{detail}")
                    fritzbox_applied_for = candidate
                    fritz_last_error = None
                    fritz_retry_delay = FRITZBOX_RETRY_MIN
                else:
                    logger.error(
                        "Fritzbox-Reapply FEHLGESCHLAGEN (nächster Versuch in %ss): %s",
                        fritz_retry_delay,
                        detail,
                    )
                    if detail != fritz_last_error:
                        send_discord(
                            f"⚠️ **Fritzbox-Reapply fehlgeschlagen**: {detail}\n"
                            f"Neuer Versuch automatisch (max. alle {FRITZBOX_RETRY_MAX // 60} min), "
                            f"Meldung erst wieder bei Erfolg oder anderem Fehler."
                        )
                    fritz_last_error = detail
                    # Regeln können jetzt auf verschiedene Knoten zeigen. Auch bei Rückkehr
                    # zum vorigen Master muss deshalb neu umgeschrieben werden.
                    fritzbox_applied_for = None
                    fritz_retry_at = now + fritz_retry_delay
                    fritz_retry_delay = min(fritz_retry_delay * 2, FRITZBOX_RETRY_MAX)

            # ── Heartbeat (Standard: 1x täglich, 0 = aus)
            if (
                DISCORD_HEARTBEAT_INTERVAL > 0
                and confirmed_master
                and now - last_heartbeat >= DISCORD_HEARTBEAT_INTERVAL
            ):
                send_discord(
                    f"🛰 **Heartbeat** — {failovers_since_heartbeat} Failover seit letztem Heartbeat\n"
                    f"```\n{curr.summary()}\n```"
                )
                last_heartbeat = now
                failovers_since_heartbeat = 0

            time.sleep(CHECK_INTERVAL)

        except KeyboardInterrupt:
            logger.info("Beendet.")
            break
        except Exception as e:
            logger.error("Fehler: %s", e, exc_info=True)
            text = f"{type(e).__name__}: {e}"
            now = time.time()
            if text != error_last_text or now - error_last_sent >= ERROR_ALERT_INTERVAL:
                send_discord(f"⚠️ **Monitor-Fehler**: {text}")
                error_last_sent = now
                error_last_text = text
            error_active = True
            time.sleep(10)


def test_fritzbox_reapply(master_key: str = "primary") -> None:
    """Einmaliger TR-064-Test: python3 opnsense-ha-monitor.py --test-fritz [primary|backup]"""
    ok, detail = reapply_fritzbox_port_forwards(master_key)
    print("OK" if ok else "FEHLER", detail)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test-fritz":
        key = sys.argv[2] if len(sys.argv) > 2 else "primary"
        if key not in NODES:
            print(f"Unbekannter Knoten: {key} (primary|backup)")
            sys.exit(1)
        check_config()
        test_fritzbox_reapply(key)
    elif len(sys.argv) > 1 and sys.argv[1] == "--test-discord":
        check_config()
        send_discord("🧪 Testnachricht vom OPNsense HA Monitor")
        print("gesendet" if DISCORD_WEBHOOK else "kein DISCORD_WEBHOOK gesetzt")
    else:
        main()
