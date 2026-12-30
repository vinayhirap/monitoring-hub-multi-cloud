#!/usr/bin/env python3
"""CloudOps site collector: polls routers / switches / firewalls over SNMP and runs ping, TCP and HTTP checks
from inside an on-prem site, then reports to the hub over HTTPS. Outbound only; honours HTTPS_PROXY.

  cloudops_collector.py --hub https://hub --enroll cak_...   one time: exchange the enrollment key for a token
  cloudops_collector.py                                      run
  cloudops_collector.py --test                               poll once, print the result, send nothing

SNMP credentials live only in the config file. Needs Python 3.8+, net-snmp (snmpget, snmpbulkwalk) and ping.
"""
import argparse
import collections
import difflib
import gzip
import ipaddress
import json
import os
import platform
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

VERSION = "1.7.0"
CONFIG_PATH = os.environ.get("CLOUDOPS_COLLECTOR_CONFIG", "/etc/cloudops-collector/config.json")
INTERVAL = 60
WORKERS = 20
MAX_REPORT_BYTES = 200_000     # the hub rejects bodies over 256 KB
# SNMP logins are only ever sent to these networks. Narrow it with "allowed_networks" in the config file.
DEFAULT_ALLOWED_NETWORKS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128", "fc00::/7"]

OID_DESCR = "1.3.6.1.2.1.1.1.0"
OID_UPTIME = "1.3.6.1.2.1.1.3.0"
OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
OID_IF_ADMIN = "1.3.6.1.2.1.2.2.1.7"
OID_IF_OPER = "1.3.6.1.2.1.2.2.1.8"
OID_IF_IN = "1.3.6.1.2.1.31.1.1.1.6"          # 64-bit counters
OID_IF_OUT = "1.3.6.1.2.1.31.1.1.1.10"
OID_IF_IN32 = "1.3.6.1.2.1.2.2.1.10"
OID_IF_OUT32 = "1.3.6.1.2.1.2.2.1.16"
OID_IF_SPEED = "1.3.6.1.2.1.31.1.1.1.15"      # Mbit/s
OID_IF_IN_ERR = "1.3.6.1.2.1.2.2.1.14"
OID_IF_OUT_ERR = "1.3.6.1.2.1.2.2.1.20"
OID_HR_CPU = "1.3.6.1.2.1.25.3.3.1.2"
OID_CISCO_CPU = "1.3.6.1.4.1.9.9.109.1.1.1.1.8"
OID_CISCO_MEM_USED = "1.3.6.1.4.1.9.9.48.1.1.1.5"
OID_CISCO_MEM_FREE = "1.3.6.1.4.1.9.9.48.1.1.1.6"

_previous = {}          # target id -> {ifIndex: (time, in, out, errors)}


# Hardware health. OIDs and status codes are from the vendors' MIB files.
OID_SYS_OBJECT = "1.3.6.1.2.1.1.2.0"           # tells us the vendor
OID_ENT_SENSOR = "1.3.6.1.2.1.99.1.1.1"        # ENTITY-SENSOR-MIB
OID_CISCO_ENV = "1.3.6.1.4.1.9.9.13.1"
OID_JNX = "1.3.6.1.4.1.2636.3.1.13.1"
OID_FGT = "1.3.6.1.4.1.12356.101.4"
OID_HP = "1.3.6.1.4.1.11.2.14.11"
OID_H3C = "1.3.6.1.4.1.25506.2.6.1.1.1.1"


OID_LLDP_LOC_PORT = "1.0.8802.1.1.2.1.3.7.1"   # .3 port id, .4 description
OID_LLDP_REM = "1.0.8802.1.1.2.1.4.1.1"         # .7 their port, .9 their name
OID_LLDP_REM_ADDR = "1.0.8802.1.1.2.1.4.2.1.3"  # the address is part of the row index
OID_CDP = "1.3.6.1.4.1.9.9.23.1.2.1.1"          # .4 address, .6 name, .7 their port
MAX_NEIGHBORS = 64
MAX_SCAN = 1024
STATE_DIR = os.environ.get("CLOUDOPS_COLLECTOR_STATE", "/var/lib/cloudops-collector")
BACKUP_KEY = "/etc/cloudops-collector/backup_key"
EVENTS_PER_REPORT = 20
SPOOL_MAX_FILES, SPOOL_MAX_BYTES, SPOOL_MAX_AGE = 3000, 200_000_000, 86400   # unsent reports kept on disk
SPOOL_REQUESTS_PER_CYCLE = 20                                                 # the hub rate-limits each collector
FLOWS_PER_REPORT, MAX_FLOW_KEYS = 20, 5000


OID_ENT_NAME = "1.3.6.1.2.1.47.1.1.1.1.7"          # entPhysicalName
OID_CISCO_SENSOR = "1.3.6.1.4.1.9.9.91.1.1.1.1"     # CISCO-ENTITY-SENSOR-MIB (Nexus and others)
OID_CISCO_FRU_POWER = "1.3.6.1.4.1.9.9.117.1.1.2.1.2"
OID_CISCO_FAN_TRAY = "1.3.6.1.4.1.9.9.117.1.4.1.1.1"
OID_CISCO_CPU_MEM = "1.3.6.1.4.1.9.9.109.1.1.1.1"   # .12 used, .13 free (KB)
OID_ARUBA_CX = "1.3.6.1.4.1.47196.4.1.1.3.11"


class SnmpError(Exception):
    pass


# ── SNMP ─────────────────────────────────────────────────────────────────

def snmp_conf(profile):
    """net-snmp client config. Written to a private file so passwords never appear in `ps`."""
    def quoted(value):
        value = str(value)
        if "\n" in value or '"' in value:
            raise SnmpError("passwords must not contain quotes or new lines")
        return f'"{value}"'
    if str(profile.get("version", "3")) == "2c":
        return f"defVersion 2c\ndefCommunity {quoted(profile.get('community', ''))}\n"
    return ("defVersion 3\n"
            f"defSecurityName {quoted(profile.get('username', ''))}\n"
            "defSecurityLevel authPriv\n"
            f"defAuthType {profile.get('auth_protocol', 'SHA')}\n"
            f"defAuthPassphrase {quoted(profile.get('auth_password', ''))}\n"
            f"defPrivType {profile.get('priv_protocol', 'AES')}\n"
            f"defPrivPassphrase {quoted(profile.get('priv_password', ''))}\n")


def allowed_address(host, networks):
    """The IP to poll. Every address the name resolves to must be inside `networks`, otherwise the SNMP login
    is not sent: whoever can add a device on the hub must not be able to point it at their own machine."""
    try:
        nets = [ipaddress.ip_network(str(n), strict=False) for n in networks]
    except (TypeError, ValueError):
        raise SnmpError("allowed_networks in the collector config is not a list of networks like 10.20.0.0/16")
    try:
        found = [info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_DGRAM)]
        addresses = [ipaddress.ip_address(a.split("%")[0]) for a in found]
    except (OSError, ValueError):
        raise SnmpError("could not resolve the device name")
    if not addresses or not all(any(a in n for n in nets) for a in addresses):
        raise SnmpError("address is outside allowed_networks in the collector config; SNMP login not sent")
    return str(addresses[0])


def parse_walk(text, root):
    """`-Oqne` output -> {index: value}."""
    out = {}
    prefix = "." + root + "."
    for line in text.splitlines():
        oid, _, value = line.partition(" ")
        if oid.startswith(prefix):
            out[oid[len(prefix):]] = value.strip().strip('"')
    return out


class Snmp:
    def __init__(self, address, port, profile):
        host = f"udp6:[{address}]" if ":" in address else address
        self.agent = f"{host}:{port or 161}"
        self.dir = tempfile.TemporaryDirectory(prefix="cloudops-snmp-")
        with open(os.path.join(self.dir.name, "snmp.conf"), "w") as fh:
            fh.write(snmp_conf(profile))
        self.env = dict(os.environ, SNMPCONFPATH=self.dir.name, MIBS="")

    def _run(self, tool, oid):
        try:
            done = subprocess.run([tool, "-Oqnet" if tool == "snmpget" else "-Oqne", "-t", "3", "-r", "1",
                                   self.agent, "." + oid], capture_output=True, timeout=60, env=self.env)
        except FileNotFoundError:
            raise SnmpError(f"{tool} is not installed (install net-snmp)")
        except subprocess.TimeoutExpired:
            raise SnmpError("timed out")
        if done.returncode:
            raise SnmpError((done.stderr.decode("utf-8", "replace").strip().splitlines() or ["no response"])[0][:200])
        return done.stdout.decode("utf-8", "replace")

    def get(self, oid):
        value = self._run("snmpget", oid).partition(" ")[2].strip().strip('"')
        return None if value.startswith("No Such") else value

    def read(self, oid):
        """A table, {} when the device has none, or None when reading it failed."""
        try:
            return parse_walk(self._run("snmpbulkwalk", oid), oid)
        except SnmpError:
            return None

    def walk(self, oid):
        return self.read(oid) or {}

    def close(self):
        self.dir.cleanup()


def to_int(value):
    match = re.match(r"^-?\d+", str(value or "").strip())
    return int(match.group()) if match else None


def average(values):
    numbers = [n for n in (to_int(v) for v in values) if n is not None]
    return round(sum(numbers) / len(numbers), 2) if numbers else None


def port_rates(before, now, speed_mbps):
    """(time, in_octets, out_octets, errors) twice -> rates. A counter that went backwards (reboot, wrap) is skipped."""
    out = {}
    seconds = now[0] - before[0]
    if seconds <= 0:
        return out
    for key, index in (("in", 1), ("out", 2)):
        if before[index] is None or now[index] is None or now[index] < before[index]:
            continue
        bps = (now[index] - before[index]) * 8 / seconds
        out[f"{key}_bps"] = round(bps, 2)
        if speed_mbps:
            out[f"{key}_util_pct"] = round(min(100.0, bps / (speed_mbps * 1_000_000) * 100), 2)
    if before[3] is not None and now[3] is not None and now[3] >= before[3]:
        out["errors_per_min"] = round((now[3] - before[3]) * 60 / seconds, 2)
    return out


def part_kind(name):
    """Which alert a failed part belongs to, from the device's own name for it."""
    if re.search(r"(?i)fan", name):
        return "fan"
    return "psu" if re.search(r"(?i)power|psu|pem\b|supply", name) else "sensor"


def highest(values):
    """Largest believable reading; vendors report 0 or 65535 for parts that have none."""
    numbers = [n for n in (to_int(v) for v in values) if n is not None and 0 < n < 200]
    return max(numbers) if numbers else None


def cisco_health(snmp):
    out = {"parts": [], "temp": highest(snmp.walk(OID_CISCO_ENV + ".3.1.3").values())}
    for table, kind in ((".3.1.6", "sensor"), (".4.1.3", "fan"), (".5.1.3", "psu")):
        for index, state in snmp.walk(OID_CISCO_ENV + table).items():
            if to_int(state) != 5:                     # 5 = not present; 1 = normal
                out["parts"].append((kind, f"{'temperature' if kind == 'sensor' else kind} {index}",
                                     to_int(state) != 1))
    # Nexus and newer platforms leave the tables above empty and use these instead.
    if out["temp"] is None:
        out["temp"] = sensor_temperature(snmp, OID_CISCO_SENSOR)
    found = {kind for kind, _, _ in out["parts"]}
    names = None
    if "fan" not in found:
        for index, state in snmp.walk(OID_CISCO_FAN_TRAY).items():
            if to_int(state) in (2, 3, 4):             # up, down, warning
                out["parts"].append(("fan", f"fan tray {index}", to_int(state) != 2))
    if "psu" not in found:
        for index, state in snmp.walk(OID_CISCO_FRU_POWER).items():
            value = to_int(state)
            if value is None or value in (3, 4):       # switched off on purpose, or not allowed power
                continue
            names = snmp.walk(OID_ENT_NAME) if names is None else names
            name = names.get(index) or f"module {index}"
            out["parts"].append(("psu", name, value in (1, 5, 6, 7, 8, 9)))
    used = sum(to_int(v) or 0 for v in snmp.walk(OID_CISCO_CPU_MEM + ".12").values())
    free = sum(to_int(v) or 0 for v in snmp.walk(OID_CISCO_CPU_MEM + ".13").values())
    if used + free:
        out["mem_fallback"] = round(used * 100 / (used + free), 2)
    return out


def aruba_state(text):
    """ArubaOS-CX reports words. True = fault, False = fine, None = nothing fitted or not recognised."""
    word = str(text or "").strip().strip('"').lower()
    if re.search(r"fault|fail|critical|warn|error|unpowered|emergency", word):
        return True
    return False if word in ("ok", "normal", "good", "min", "max") else None


def aruba_cx_health(snmp):
    out = {"parts": [], "temp": None}
    for table, name_column, state_column, kind in ((".5.1.1", ".4", ".5", "fan"), (".2.1.1", ".3", ".4", "psu"),
                                                   (".3.1.1", ".5", ".6", "sensor")):
        names = snmp.walk(OID_ARUBA_CX + table + name_column)
        for index, text in snmp.walk(OID_ARUBA_CX + table + state_column).items():
            bad = aruba_state(text)
            if bad is not None:
                out["parts"].append((kind, str(names.get(index) or f"{kind} {index}").strip('"'), bad))
    celsius = [n / 1000 for n in (to_int(v) for v in snmp.walk(OID_ARUBA_CX + ".3.1.1.7").values())
               if n is not None and 0 < n < 200_000]
    if celsius:
        out["temp"] = round(max(celsius), 1)
    return out


def juniper_health(snmp):
    names, state = snmp.walk(OID_JNX + ".5"), snmp.walk(OID_JNX + ".6")
    cpu, mem = snmp.walk(OID_JNX + ".8"), snmp.walk(OID_JNX + ".11")
    engines = [i for i, n in names.items() if "Routing Engine" in n] or list(names)
    return {"parts": [(part_kind(n), n, to_int(state.get(i)) == 6) for i, n in names.items() if i in state],
            "temp": highest(snmp.walk(OID_JNX + ".7").values()),
            "cpu": highest(cpu.get(i) for i in engines), "mem": highest(mem.get(i) for i in engines)}


def fortinet_health(snmp):
    names = snmp.walk(OID_FGT + ".3.2.1.2")
    values, alarms = snmp.walk(OID_FGT + ".3.2.1.3"), snmp.walk(OID_FGT + ".3.2.1.4")
    temps = [values.get(i) for i, n in names.items() if re.search(r"(?i)temp", n)]
    return {"parts": [(part_kind(n), n, to_int(alarms.get(i)) == 1) for i, n in names.items() if i in alarms],
            "temp": highest(temps),
            "cpu": to_int(snmp.get(OID_FGT + ".1.3.0")), "mem": to_int(snmp.get(OID_FGT + ".1.4.0"))}


def hpe_health(snmp):
    """HPE ProCurve / ArubaOS-Switch."""
    names, state = snmp.walk(OID_HP + ".1.2.6.1.7"), snmp.walk(OID_HP + ".1.2.6.1.4")
    total = sum(to_int(v) or 0 for v in snmp.walk(OID_HP + ".5.1.1.2.2.1.1.5").values())
    free = sum(to_int(v) or 0 for v in snmp.walk(OID_HP + ".5.1.1.2.2.1.1.6").values())
    return {"parts": [(part_kind(names.get(i, "")), names.get(i) or f"sensor {i}", to_int(v) in (2, 3))
                      for i, v in state.items() if to_int(v) in (2, 3, 4)],
            "cpu": to_int(snmp.get(OID_HP + ".5.1.9.6.1.0")),
            "mem": round((total - free) * 100 / total, 2) if total else None}


def comware_health(snmp):
    """HPE Comware (H3C)."""
    kinds = {41: "fan", 51: "psu", 61: "psu", 71: "sensor", 81: "sensor", 91: "sensor"}
    status = {i: to_int(v) for i, v in snmp.walk(OID_H3C + ".19").items()}
    parts = [(kinds[code], f"part {i}", True) for i, code in status.items() if code in kinds]
    if status:                                         # the table was read, so "no fault" is a real answer
        parts += [(kind, "", False) for kind in ("fan", "psu", "sensor")]
    return {"parts": parts, "temp": highest(snmp.walk(OID_H3C + ".12").values()),
            "cpu": highest(snmp.walk(OID_H3C + ".6").values()), "mem": highest(snmp.walk(OID_H3C + ".8").values())}


def sensor_temperature(snmp, table=OID_ENT_SENSOR):
    """Standard ENTITY-SENSOR-MIB (or Cisco's copy of it): the hottest working Celsius sensor."""
    kinds = snmp.walk(table + ".1")
    celsius = [i for i, k in kinds.items() if to_int(k) == 8]
    if not celsius:
        return None
    scale, digits = snmp.walk(table + ".2"), snmp.walk(table + ".3")
    value, status = snmp.walk(table + ".4"), snmp.walk(table + ".5")
    temps = []
    for i in celsius:
        raw = to_int(value.get(i))
        if raw is None or to_int(status.get(i)) != 1:
            continue
        temp = raw * 10 ** (3 * ((to_int(scale.get(i)) or 9) - 9)) / 10 ** (to_int(digits.get(i)) or 0)
        if 0 < temp < 200:
            temps.append(temp)
    return round(max(temps), 1) if temps else None


VENDORS = {9: cisco_health, 2636: juniper_health, 12356: fortinet_health, 11: hpe_health, 25506: comware_health,
           47196: aruba_cx_health}


def hardware_health(snmp):
    """-> (metrics, names of failed parts). A reading the device does not give is left out, never guessed."""
    vendor = re.search(r"3\.6\.1\.4\.1\.(\d+)", str(snmp.get(OID_SYS_OBJECT) or ""))
    reader = VENDORS.get(int(vendor.group(1))) if vendor else None
    health = reader(snmp) if reader else {"parts": []}
    metrics = {}
    temp = health.get("temp") or sensor_temperature(snmp)
    for key, value in (("net_temp_c", temp), ("net_cpu_percent", health.get("cpu")),
                       ("net_mem_used_percent", health.get("mem"))):
        if value is not None:
            metrics[key] = value
    if health.get("mem_fallback") is not None:
        metrics["net_mem_fallback"] = health["mem_fallback"]
    for kind in ("fan", "psu", "sensor"):
        states = [bad for k, _, bad in health["parts"] if k == kind]
        if states:
            metrics[f"net_{kind}_fault_pct"] = 100 if any(states) else 0
    return metrics, [name for _, name, bad in health["parts"] if bad]


def lldp_neighbors(snmp):
    """None when the table could not be read."""
    names = snmp.read(OID_LLDP_REM + ".9")
    if names is None:
        return None
    if not names:
        return []
    ports = snmp.walk(OID_LLDP_REM + ".7")
    local = snmp.walk(OID_LLDP_LOC_PORT + ".4") or snmp.walk(OID_LLDP_LOC_PORT + ".3")
    addresses = {}
    for index in snmp.walk(OID_LLDP_REM_ADDR):     # timeMark.localPort.remIndex.1(IPv4).4.a.b.c.d
        parts = index.split(".")
        if len(parts) == 9 and parts[3:5] == ["1", "4"]:
            addresses[".".join(parts[:3])] = ".".join(parts[5:])
    return [{"name": name, "port": local.get((index.split(".") + [""])[1], ""), "remote_port": ports.get(index, ""),
             "address": addresses.get(index, "")} for index, name in names.items()]


def cdp_address(value):
    """CDP gives the address as 4 raw bytes, printed by net-snmp as hex."""
    match = re.fullmatch(r"\s*((?:[0-9A-Fa-f]{2}\s+){3}[0-9A-Fa-f]{2})\s*", value or "")
    return ".".join(str(int(part, 16)) for part in match.group(1).split()) if match else ""


def cdp_neighbors(snmp, port_names):
    names = snmp.walk(OID_CDP + ".6")
    if not names:
        return []
    addresses, ports = snmp.walk(OID_CDP + ".4"), snmp.walk(OID_CDP + ".7")
    return [{"name": name, "port": port_names.get(index.split(".")[0], ""), "remote_port": ports.get(index, ""),
             "address": cdp_address(addresses.get(index))} for index, name in names.items()]


def read_neighbors(snmp, port_names):
    """LLDP, plus CDP for devices LLDP does not show. None = unknown, so the hub keeps what it had."""
    lldp = lldp_neighbors(snmp)
    cdp = cdp_neighbors(snmp, port_names)
    if lldp is None and not cdp:
        return None
    out, seen = [], set()
    for n in (lldp or []) + cdp:
        key = n["name"].split(".")[0].lower()
        if key and key not in seen:
            seen.add(key)
            out.append({k: str(v)[:100] for k, v in n.items()})
    return out[:MAX_NEIGHBORS]


def poll_snmp(target, profile, networks=DEFAULT_ALLOWED_NETWORKS):
    snmp = Snmp(allowed_address(target["address"], networks), target.get("port"), profile)
    try:
        uptime = to_int(snmp.get(OID_UPTIME))          # raises when the device does not answer
        metrics = {}
        if uptime is not None:
            metrics["net_uptime_seconds"] = uptime // 100
        info = (snmp.get(OID_DESCR) or "").replace("\n", " ")[:255]

        cpu = average(snmp.walk(OID_CISCO_CPU).values())
        if cpu is None:
            cpu = average(snmp.walk(OID_HR_CPU).values())
        if cpu is not None:
            metrics["net_cpu_percent"] = cpu
        used = sum(to_int(v) or 0 for v in snmp.walk(OID_CISCO_MEM_USED).values())
        free = sum(to_int(v) or 0 for v in snmp.walk(OID_CISCO_MEM_FREE).values())
        if used + free > 0:
            metrics["net_mem_used_percent"] = round(used * 100 / (used + free), 2)

        try:
            health, faults = hardware_health(snmp)
        except SnmpError:
            health, faults = {}, []                    # never lose the rest of the reading over a health table
        fallback = health.pop("net_mem_fallback", None)      # only when the classic memory table is empty
        if fallback is not None and "net_mem_used_percent" not in metrics:
            metrics["net_mem_used_percent"] = fallback
        metrics.update(health)
        if faults:
            info = f"Fault: {', '.join(faults[:5])}. {info}"[:255]

        names = snmp.read(OID_IF_NAME)
        if names == {}:                                # old devices have no ifName
            names = snmp.read(OID_IF_DESCR)
        admin, oper = snmp.read(OID_IF_ADMIN), snmp.read(OID_IF_OPER)
        result = {"ok": True, "info": info, "metrics": metrics}
        neighbors = read_neighbors(snmp, names or {})
        if neighbors is not None:
            result["neighbors"] = neighbors
        if not names or not admin or not oper:
            return result                              # port list unknown this time: the hub keeps what it had
        speed = snmp.walk(OID_IF_SPEED)
        ins = snmp.walk(OID_IF_IN) or snmp.walk(OID_IF_IN32)
        outs = snmp.walk(OID_IF_OUT) or snmp.walk(OID_IF_OUT32)
        err_in, err_out = snmp.walk(OID_IF_IN_ERR), snmp.walk(OID_IF_OUT_ERR)

        only = profile.get("ports")                    # optional regex to pick ports
        now, state, ports, shut = time.time(), {}, [], []
        before = _previous.get(target["id"], {})
        for index in sorted(names, key=lambda i: to_int(i) or 0):
            name = names[index]
            if re.match(r"(?i)^(lo|null|loopback)", name) or (only and not re.search(only, name)):
                continue                               # virtual, or not one of the chosen ports
            if to_int(admin.get(index)) == 2:          # shut on purpose: the hub closes its alerts
                shut.append(name)
                continue
            if to_int(admin.get(index)) != 1 or to_int(oper.get(index)) is None:
                continue
            errors = [to_int(err_in.get(index)), to_int(err_out.get(index))]
            state[index] = (now, to_int(ins.get(index)), to_int(outs.get(index)),
                            None if None in errors else sum(errors))
            port = {"name": name, "up": to_int(oper.get(index)) == 1, "speed_mbps": to_int(speed.get(index))}
            if index in before:
                port.update(port_rates(before[index], state[index], port["speed_mbps"]))
            ports.append(port)
        _previous[target["id"]] = state
        result.update(ports=ports[:128], shut=shut[:512])
        return result
    finally:
        snmp.close()


# ── service checks ───────────────────────────────────────────────────────

def parse_ping(text):
    """Linux ping summary -> (loss percent, average ms or None)."""
    loss = re.search(r"([\d.]+)% packet loss", text)
    rtt = re.search(r"= [\d.]+/([\d.]+)/", text)
    return (float(loss.group(1)) if loss else 100.0, float(rtt.group(1)) if rtt else None)


def check_ping(target):
    done = subprocess.run(["ping", "-n", "-c", "4", "-W", "2", "--", target["address"]],
                          capture_output=True, timeout=30, env=dict(os.environ, LC_ALL="C"))
    loss, latency = parse_ping(done.stdout.decode("utf-8", "replace"))
    metrics = {"check_packet_loss_pct": loss}
    if latency is not None:
        metrics["check_latency_ms"] = latency
    return {"ok": loss < 100, "metrics": metrics, "error": None if loss < 100 else "no ping reply"}


def check_tcp(target):
    start = time.time()
    with socket.create_connection((target["address"], int(target["port"])), timeout=5):
        pass
    return {"ok": True, "metrics": {"check_latency_ms": round((time.time() - start) * 1000, 2)}}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def tls_context(ca_file=None):
    """System trust store, plus the site's own CA / self-signed certificates when "ca_file" is configured."""
    context = ssl.create_default_context()
    if ca_file:
        context.load_verify_locations(cafile=ca_file)
    return context


def cert_days_left(host, port, context):
    """Days until the certificate expires."""
    with socket.create_connection((host, port), timeout=5) as raw, context.wrap_socket(raw, server_hostname=host) as tls:
        expires = ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"])
    return max(0, int((expires - time.time()) // 86400))


def check_http(target, ca_file=None):
    url = target["address"]
    # Internal checks go direct, never through the proxy used to reach the hub.
    context = tls_context(ca_file)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    start = time.time()
    try:
        with opener.open(url, timeout=10) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        out = {"ok": False, "error": reason[:200], "metrics": {}}
        if "certificate has expired" in reason:
            out["metrics"]["check_cert_days_left"] = 0
        return out
    metrics = {"check_latency_ms": round((time.time() - start) * 1000, 2)}
    parts = urlsplit(url)
    if parts.scheme == "https":
        days = cert_days_left(parts.hostname, parts.port or 443, context)
        metrics["check_cert_days_left"] = days
    ok = status < 400
    return {"ok": ok, "metrics": metrics, "error": None if ok else f"HTTP {status}"}


def run_target(target, config):
    try:
        if target["kind"] == "snmp":
            name = target.get("credential_profile") or "default"
            profile = config.get("profiles", {}).get(name)
            if not profile:
                raise SnmpError(f"credential profile '{name}' is not in the collector config")
            result = poll_snmp(target, profile, config.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS))
        elif target["kind"] == "http":
            result = check_http(target, config.get("ca_file"))
        else:
            result = {"ping": check_ping, "tcp": check_tcp}[target["kind"]](target)
    except Exception as exc:                            # one bad target never stops the others
        result = {"ok": False, "error": str(exc)[:200] or exc.__class__.__name__}
    result["id"] = target["id"]
    return result


def scan(cidr, networks, ping=check_ping):
    """Addresses in `cidr` that answer ping. Sends no login of any kind."""
    try:
        wanted = ipaddress.ip_network(cidr, strict=False)
        allowed = [ipaddress.ip_network(str(n), strict=False) for n in networks]
    except (TypeError, ValueError):
        sys.exit("Give a subnet like 10.20.1.0/24")
    if not any(wanted.version == n.version and wanted.subnet_of(n) for n in allowed):
        sys.exit("That subnet is outside allowed_networks in the collector config")
    if wanted.num_addresses > MAX_SCAN:
        sys.exit(f"Scan at most {MAX_SCAN} addresses at a time")

    def alive(address):
        try:
            return address if ping({"address": address})["ok"] else None
        except (OSError, subprocess.SubprocessError):
            return None
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return [a for a in pool.map(alive, [str(h) for h in wanted.hosts()]) if a]


# ── device logs (syslog, SNMP traps) and config changes ───────────────────

class Inbox:
    """Messages waiting to be reported. Only senders that are monitored targets are kept."""
    def __init__(self):
        self.lock, self.sources, self.queues = threading.Lock(), {}, {}

    def set_sources(self, targets):
        sources = {}
        for t in targets:
            if t["kind"] == "http":
                continue
            try:
                for info in socket.getaddrinfo(t["address"], None, type=socket.SOCK_DGRAM):
                    sources.setdefault(info[4][0], t["id"])
            except OSError:
                pass
        self.sources = sources

    def put(self, target_id, source, severity, message):
        with self.lock:
            queue = self.queues.setdefault(target_id, collections.deque(maxlen=200))
            queue.append({"source": source, "severity": severity, "message": message[:500]})

    def received(self, address, source, severity, message):
        target_id = self.sources.get(address.replace("::ffff:", ""))
        if target_id is not None:
            self.put(target_id, source, severity, message)

    def drain(self, target_id):
        with self.lock:
            queue = self.queues.get(target_id)
            return [queue.popleft() for _ in range(min(len(queue), EVENTS_PER_REPORT))] if queue else []

    def requeue(self, results):
        """The report did not reach the hub: keep the messages for the next cycle."""
        with self.lock:
            for r in results:
                if r.get("events"):
                    self.queues.setdefault(r["id"], collections.deque(maxlen=200)).extendleft(reversed(r["events"]))


INBOX = Inbox()


def parse_ip(packet):
    """An IPv4 / IPv6 header -> (src, dst, protocol, port), or None."""
    try:
        version = packet[0] >> 4
        if version == 4:
            start, proto = (packet[0] & 15) * 4, packet[9]
            src, dst = socket.inet_ntoa(packet[12:16]), socket.inet_ntoa(packet[16:20])
        elif version == 6:
            start, proto = 40, packet[6]
            src, dst = (socket.inet_ntop(socket.AF_INET6, packet[a:a + 16]) for a in (8, 24))
        else:
            return None
        port = 0
        if proto in (6, 17) and len(packet) >= start + 4:
            port = min((p for p in struct.unpack_from("!HH", packet, start) if p), default=0)
        return src, dst, proto, port
    except (IndexError, ValueError, OSError, struct.error):
        return None


def parse_sflow(data):
    """sFlow v5: sampled packet headers. Bytes are multiplied by the sampling rate, so they are estimates."""
    out = []
    try:
        offset = 8 + (16 if struct.unpack_from("!I", data, 4)[0] == 2 else 4)
        count = struct.unpack_from("!I", data, offset + 12)[0]
        offset += 16
        for _ in range(min(count, 64)):
            sample, length = struct.unpack_from("!II", data, offset)
            position, stop = offset + 8, offset + 8 + length
            offset = stop
            if sample not in (1, 3) or stop > len(data):      # flow samples only
                continue
            rate = struct.unpack_from("!I", data, position + (8 if sample == 1 else 12))[0]
            position += 32 if sample == 1 else 44
            records = struct.unpack_from("!I", data, position - 4)[0]
            for _ in range(min(records, 16)):
                kind, size = struct.unpack_from("!II", data, position)
                body = data[position + 8:position + 8 + size]
                position += 8 + size
                if kind != 1 or len(body) < 16:                # raw packet header
                    continue
                protocol, frame_length = struct.unpack_from("!II", body)
                header = body[16:16 + struct.unpack_from("!I", body, 12)[0]]
                if protocol == 1:                              # Ethernet, with any VLAN tags
                    at = 12
                    while header[at:at + 2] in (b"\x81\x00", b"\x88\xa8"):
                        at += 4
                    if header[at:at + 2] not in (b"\x08\x00", b"\x86\xdd"):
                        continue
                    header = header[at + 2:]
                elif protocol not in (11, 12):                 # already IPv4 / IPv6
                    continue
                parsed = parse_ip(header)
                if parsed:
                    out.append((*parsed, frame_length * max(1, rate)))
    except (struct.error, IndexError):
        pass
    return out


def parse_netflow(data, exporter, templates):
    """NetFlow v5 / v9 and IPFIX -> [(src, dst, protocol, port, bytes)]. Anything malformed is dropped."""
    out = []

    def service(a, b):                                  # the well-known side of a conversation
        return min((p for p in (a, b) if p), default=0)
    try:
        if data[:4] == b"\x00\x00\x00\x05":
            return parse_sflow(data)
        version = struct.unpack_from("!H", data)[0]
        if version == 5:
            count, sampling = struct.unpack_from("!H", data, 2)[0], struct.unpack_from("!H", data, 22)[0] & 0x3FFF
            for offset in range(24, 24 + min(count, 30) * 48, 48):
                src, dst = data[offset:offset + 4], data[offset + 4:offset + 8]
                octets = struct.unpack_from("!I", data, offset + 20)[0]
                sport, dport = struct.unpack_from("!HH", data, offset + 32)
                out.append((socket.inet_ntoa(src), socket.inet_ntoa(dst), data[offset + 38],
                            service(sport, dport), octets * max(1, sampling)))
            return out
        if version not in (9, 10):
            return out
        offset, end = (20, len(data)) if version == 9 else (16, min(len(data), struct.unpack_from("!H", data, 2)[0]))
        domain = struct.unpack_from("!I", data, 16 if version == 9 else 12)[0]
        template_set = 0 if version == 9 else 2
        while offset + 4 <= end:
            set_id, length = struct.unpack_from("!HH", data, offset)
            if length < 4 or offset + length > end:
                break
            position, stop = offset + 4, offset + length
            if set_id == template_set:
                while position + 4 <= stop:
                    template_id, fields = struct.unpack_from("!HH", data, position)
                    position += 4
                    if template_id < 256 or not 0 < fields <= 128:
                        break
                    spec, usable = [], True
                    for _ in range(fields):
                        kind, size = struct.unpack_from("!HH", data, position)
                        position += 4
                        if version == 10 and kind & 0x8000:     # vendor field: skip its enterprise number
                            position += 4
                            kind = -1
                        usable = usable and size != 65535       # variable length is not supported
                        spec.append((kind, size))
                    if usable and len(templates) < 1000:
                        templates[(exporter, domain, template_id)] = spec
            elif set_id >= 256:
                spec = templates.get((exporter, domain, set_id))
                width = sum(size for _, size in spec) if spec else 0
                while width and position + width <= stop:
                    record, at = {}, position
                    for kind, size in spec:
                        record[kind] = data[at:at + size]
                        at += size
                    position += width
                    number = lambda k: int.from_bytes(record.get(k, b""), "big")
                    src, dst = record.get(8) or record.get(27), record.get(12) or record.get(28)
                    if not src or not dst:
                        continue
                    family = socket.AF_INET if len(src) == 4 else socket.AF_INET6
                    out.append((socket.inet_ntop(family, src), socket.inet_ntop(family, dst), number(4),
                                service(number(7), number(11)), number(1) or number(85)))
            offset += length
    except (struct.error, ValueError, OSError, IndexError):
        pass
    return out


class Flows:
    """Bytes per conversation since the last report, per monitored exporter."""
    def __init__(self):
        self.lock, self.totals = threading.Lock(), {}

    def add(self, target_id, records):
        with self.lock:
            table = self.totals.setdefault(target_id, {})
            for src, dst, proto, port, octets in records:
                key = (src, dst, proto, port)
                if key in table or len(table) < MAX_FLOW_KEYS:
                    table[key] = table.get(key, 0) + octets

    def drain(self, target_id):
        with self.lock:
            table = self.totals.pop(target_id, {})
        top = sorted(table.items(), key=lambda item: -item[1])[:FLOWS_PER_REPORT]
        return [[*key, octets] for key, octets in top]


FLOWS = Flows()


def netflow_listener(port):
    templates = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", port))
        while True:
            data, sender = sock.recvfrom(9000)
            target_id = INBOX.sources.get(sender[0])
            if target_id is not None:
                FLOWS.add(target_id, parse_netflow(data, sender[0], templates))


def parse_syslog(data):
    """-> (severity 0..7, text). A message without a priority counts as a warning."""
    text = data.decode("utf-8", "replace").strip("\x00\r\n ")
    match = re.match(r"<(\d{1,3})>", text)
    if not match:
        return 4, text
    return int(match.group(1)) % 8, text[match.end():]


def parse_trap(line):
    """One line of snmptrapd output -> (sender address, text), or None."""
    parts = line.rstrip("\n").split("|", 2)
    match = re.search(r"\[([0-9a-fA-F.:]+)\]", parts[1]) if len(parts) == 3 and parts[0] == "TRAP" else None
    if not match:
        return None
    varbinds = [v for v in parts[2].split("\t") if not v.startswith(".1.3.6.1.2.1.1.3.0 ")]   # drop uptime
    return match.group(1), "; ".join(varbinds)


def syslog_listener(port, max_severity):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", port))
        while True:
            data, sender = sock.recvfrom(4096)
            severity, text = parse_syslog(data)
            if severity <= max_severity:
                INBOX.received(sender[0], "syslog", severity, text)


def trap_config(users):
    """snmptrapd settings. v1/v2c are accepted from monitored devices; v3 needs the sender's engine id and keys."""
    lines = ["disableAuthorization yes"]
    for user in users:
        values = [str(user.get(k) or "") for k in ("engine_id", "username", "auth_password", "priv_password")]
        engine, name, auth, priv = values
        if (not re.fullmatch(r"0x[0-9A-Fa-f]{10,64}", engine) or not re.fullmatch(r"[\w.-]{1,32}", name)
                or any(len(p) < 8 or re.search(r'["\\\s]', p) for p in (auth, priv))):
            print(f"trap user {name or '?'} skipped: check engine_id (0x...), username and the two passwords "
                  "(8+ characters, no spaces or quotes)", file=sys.stderr, flush=True)
            continue
        lines.append(f"createUser -e {engine} {name} {user.get('auth_protocol', 'SHA')} {auth} "
                     f"{user.get('priv_protocol', 'AES')} {priv}")
        lines.append(f"authUser log {name} priv")
    return "\n".join(lines) + "\n"


def trap_severity(text):
    return 3 if re.search(r"\.1\.3\.6\.1\.6\.3\.1\.1\.5\.3(?!\d)", text) else 4     # linkDown is an error


def trap_listener(port, users=()):
    """SNMP traps, decoded by net-snmp's snmptrapd. The sender check above is the filter."""
    conf = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
    conf.write(trap_config(users))
    conf.close()
    process = subprocess.Popen(
        ["snmptrapd", "-f", "-C", "-c", conf.name, "-Lo", "-On", "-F", "TRAP|%b|%v\n", f"udp:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
        env=dict(os.environ, MIBS="", SNMP_PERSISTENT_DIR=os.path.join(STATE_DIR, "snmp")))
    for line in process.stdout:
        trap = parse_trap(line)
        if trap:
            INBOX.received(trap[0], "trap", trap_severity(trap[1]), trap[1])
    print(f"snmptrapd stopped (is port {port} free?)", file=sys.stderr, flush=True)


def start_listeners(config):
    listen = config.get("listen") or {}
    jobs = []
    if listen.get("syslog_port"):
        jobs.append((syslog_listener, (int(listen["syslog_port"]), int(listen.get("syslog_max_severity", 4)))))
    if listen.get("trap_port"):
        jobs.append((trap_listener, (int(listen["trap_port"]), listen.get("trap_users") or [])))
    for key in ("netflow_port", "sflow_port"):
        if listen.get(key):
            jobs.append((netflow_listener, (int(listen[key]),)))

    def guarded(job, args):
        try:
            job(*args)
        except Exception as exc:
            print(f"{job.__name__} failed: {exc}", file=sys.stderr, flush=True)
    for job, args in jobs:
        threading.Thread(target=guarded, args=(job, args), daemon=True).start()


VOLATILE = re.compile(r"(?i)^(!|#|Building configuration|Current configuration|ntp clock-period|#config-version)"
                      r"|Last configuration change|set (password|passwd|psksecret) ENC ")


def clean_config(text):
    """Drop lines that differ on every read, so only real changes count."""
    return [line.rstrip() for line in text.splitlines() if line.strip() and not VOLATILE.search(line.strip())]


def ssh_config(address, device):
    command = ["ssh", "-i", BACKUP_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={STATE_DIR}/known_hosts",
               "-l", str(device["user"]), "--", address, str(device.get("command", "show running-config"))]
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=90,
                            stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise RuntimeError((result.stderr.strip().splitlines() or ["ssh failed"])[-1][:200])
    return result.stdout


def backup_one(target, device, networks, fetch=ssh_config):
    """Saves the config here (it holds secrets, so it is never sent). Returns a message when something changed."""
    lines = clean_config(fetch(allowed_address(target["address"], networks), device))
    if len(lines) < 5:
        raise RuntimeError("the device returned almost nothing; check the command")
    folder = os.path.join(STATE_DIR, "configs")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, f"target-{int(target['id'])}.cfg")
    try:
        with open(path) as fh:
            old = fh.read().splitlines()
    except FileNotFoundError:
        old = None
    if old == lines:
        return None
    if old is not None:
        os.replace(path, path + time.strftime(".%Y%m%d-%H%M%S"))
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    if old is None:
        return "First config backup saved"
    diff = list(difflib.unified_diff(old, lines, lineterm="", n=0))[2:]
    added, removed = sum(d.startswith("+") for d in diff), sum(d.startswith("-") for d in diff)
    return f"Configuration changed: {added} lines added, {removed} removed"


def config_diff(target_id):
    """The last change of one saved config, as text."""
    path = os.path.join(STATE_DIR, "configs", f"target-{int(target_id)}.cfg")
    folder, base = os.path.split(path)
    try:
        older = sorted(n for n in os.listdir(folder) if n.startswith(base + "."))
        with open(path) as fh:
            new = fh.read().splitlines()
    except FileNotFoundError:
        return "No saved config for that device yet."
    if not older:
        return "Saved once; it has not changed since."
    with open(os.path.join(folder, older[-1])) as fh:
        old = fh.read().splitlines()
    return "\n".join(difflib.unified_diff(old, new, older[-1], base, lineterm="", n=2))


class Backups:
    """Runs in the background: a slow device must not delay polling."""
    def __init__(self):
        self.last, self.thread = 0, None

    def maybe_start(self, targets, config):
        settings = config.get("config_backup") or {}
        devices = settings.get("devices") or {}       # only devices named here are ever logged in to
        interval = max(1, float(settings.get("interval_hours", 6))) * 3600
        if not devices or (self.thread and self.thread.is_alive()) or time.time() - self.last < interval:
            return
        wanted = [(t, devices[t["address"]]) for t in targets if t["address"] in devices]
        if not wanted:
            return
        self.last = time.time()
        networks = config.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS)

        def work():
            for target, device in wanted:
                try:
                    message = backup_one(target, device, networks)
                    if message:
                        INBOX.put(target["id"], "config", 5, message)
                except Exception as exc:
                    INBOX.put(target["id"], "config", 3, f"Config backup failed: {exc}")
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()


BACKUPS = Backups()


# ── hub ──────────────────────────────────────────────────────────────────

def hub_request(config, path, body=None, token=None):
    request = urllib.request.Request(config["hub_url"].rstrip("/") + path,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(request, timeout=30) as response:      # honours HTTPS_PROXY
        return json.loads(response.read())


def batches(results, limit=MAX_REPORT_BYTES):
    """Split results so each report body stays under the hub's size limit."""
    batch, size = [], 0
    for result in results:
        length = len(json.dumps(result)) + 2
        if batch and size + length > limit:
            yield batch
            batch, size = [], 0
        batch.append(result)
        size += length
    if batch:
        yield batch


# ── nothing is lost while the hub is unreachable ──

def spool_dir():
    return os.path.join(STATE_DIR, "spool")


def spool_files():
    try:
        return sorted(os.path.join(spool_dir(), n) for n in os.listdir(spool_dir()) if n.endswith(".json.gz"))
    except FileNotFoundError:
        return []


def write_private(path, value, opener=open):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    os.close(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    with opener(path + ".tmp", "wt") as fh:
        json.dump(value, fh)
    os.replace(path + ".tmp", path)                      # never a half-written file


def spool_save(results):
    write_private(os.path.join(spool_dir(), f"{time.time_ns()}.json.gz"), results, gzip.open)
    files = spool_files()
    size = sum(os.path.getsize(f) for f in files)
    while files and (len(files) > SPOOL_MAX_FILES or size > SPOOL_MAX_BYTES):
        oldest = files.pop(0)
        size -= os.path.getsize(oldest)
        os.remove(oldest)


def send_results(config, results):
    """The hub gets each reading's age, not a clock time, so a wrong clock here cannot confuse it."""
    now = time.time()
    fresh = [{**{k: v for k, v in r.items() if k != "at"}, "age": max(0, int(now - r.get("at", now)))}
             for r in results if now - r.get("at", now) < SPOOL_MAX_AGE]
    requests = 0
    for batch in batches(fresh):
        requests += 1
        try:
            hub_request(config, "/api/onprem/collector/report", {"results": batch}, token=config["token"])
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 413, 422):          # the hub will never take these: do not retry forever
                raise
            print(f"hub refused a report (HTTP {exc.code}); dropped", file=sys.stderr, flush=True)
    return requests


def deliver(config, results):
    """Oldest first. Whatever cannot be sent is kept on disk for the next cycle."""
    try:
        used = 0
        for path in spool_files():
            if used >= SPOOL_REQUESTS_PER_CYCLE:
                break
            try:
                with gzip.open(path, "rt") as fh:
                    old = json.load(fh)
            except (ValueError, EOFError, gzip.BadGzipFile):
                old = []                                 # damaged file
            used += send_results(config, old)
            os.remove(path)
        send_results(config, results)
    except Exception:
        try:
            spool_save(results)
        except OSError as exc:                           # no writable state folder: keep at least the messages
            print(f"cannot keep unsent readings: {exc}", file=sys.stderr, flush=True)
            INBOX.requeue(results)
        raise


class Scans:
    """Subnet scans requested on the hub. One at a time, in the background."""
    def __init__(self):
        self.pending, self.thread = [], None

    def maybe_start(self, config):
        if not self.pending or (self.thread and self.thread.is_alive()):
            return
        job = self.pending.pop(0)

        def work():
            reply = {"id": job["id"], "found": [], "error": None}
            try:
                for address in scan(str(job["cidr"]), config.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS)):
                    try:
                        name = socket.gethostbyaddr(address)[0]
                    except OSError:
                        name = ""
                    reply["found"].append({"address": address, "name": name})
            except SystemExit as exc:                        # scan() explains refusals this way
                reply["error"] = str(exc)
            except Exception as exc:
                reply["error"] = f"scan failed: {exc}"[:200]
            try:
                hub_request(config, "/api/onprem/collector/scan-result", reply, token=config["token"])
            except Exception as exc:
                print(f"could not send the scan result: {exc}", file=sys.stderr, flush=True)
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()


SCANS = Scans()


def load_targets(config):
    """The hub's list, or the last one it gave while the hub is unreachable."""
    cache = os.path.join(STATE_DIR, "targets.json")
    try:
        reply = hub_request(config, f"/api/onprem/collector/targets?version={VERSION}", token=config["token"])
        targets = reply["targets"]
        SCANS.pending.extend(reply.get("scans") or [])
    except urllib.error.HTTPError as exc:
        if exc.code < 500 and exc.code != 429:           # revoked or refused: do not carry on from the cache
            raise
        error = exc
    except (OSError, ValueError) as exc:
        error = exc
    else:
        try:
            write_private(cache, targets)
        except OSError:
            pass
        return targets
    try:
        with open(cache) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        raise error


def require_https(url, insecure):
    if not url.startswith("https://") and not insecure:
        sys.exit("The hub URL must start with https:// (use --insecure-dev only on a test system)")


def load_config():
    try:
        with open(CONFIG_PATH) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"profiles": {}}


def save_config(config):
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(config, fh, indent=2)


def enroll(config, hub, key, insecure):
    require_https(hub, insecure)
    config["hub_url"], config["insecure_dev"] = hub, insecure
    reply = hub_request(config, "/api/host-agents/enroll", {
        "enrollment_key": key, "hostname": "collector-" + socket.gethostname(), "os": "linux",
        "arch": platform.machine() or "unknown", "agent_version": VERSION})
    config["token"] = reply["agent_token"]
    config.setdefault("allowed_networks", DEFAULT_ALLOWED_NETWORKS)
    config.setdefault("profiles", {}).setdefault("default", {
        "version": "3", "username": "CHANGE-ME", "auth_protocol": "SHA", "auth_password": "CHANGE-ME",
        "priv_protocol": "AES", "priv_password": "CHANGE-ME"})
    save_config(config)
    print(f"Enrolled. Edit the SNMP login in {CONFIG_PATH}")


def cycle(config, send=True):
    targets = load_targets(config)
    INBOX.set_sources(targets)
    workers = max(WORKERS, min(128, len(targets) // 4))        # a big site with dead devices still fits a cycle

    def poll(target):
        result = run_target(target, config)
        result["at"] = int(time.time())
        return result
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(poll, targets))
    if send:
        BACKUPS.maybe_start(targets, config)
        SCANS.maybe_start(config)
        for result in results:
            events, flows = INBOX.drain(result["id"]), FLOWS.drain(result["id"])
            if events:
                result["events"] = events
            if flows:
                result["flows"] = flows
        deliver(config, results)
    return results


def main():
    parser = argparse.ArgumentParser(description="CloudOps site collector")
    parser.add_argument("--hub")
    parser.add_argument("--enroll", metavar="KEY")
    parser.add_argument("--insecure-dev", action="store_true", help="allow http:// (test systems only)")
    parser.add_argument("--test", action="store_true", help="poll once and print; send nothing")
    parser.add_argument("--scan", metavar="SUBNET", help="list addresses that answer ping, then exit")
    parser.add_argument("--config-diff", metavar="ADDRESS", help="show the last config change of a device")
    args = parser.parse_args()
    config = load_config()
    if args.config_diff:
        matches = [t for t in load_targets(config) if t["address"] == args.config_diff]
        if not matches:
            sys.exit("No monitored device has that address")
        for target in matches:
            print(config_diff(target["id"]))
        return
    if args.scan:
        found = scan(args.scan, config.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS))
        for address in found:
            try:
                name = socket.gethostbyaddr(address)[0]
            except OSError:
                name = ""
            print(f"{address}\t{name}")
        print(f"{len(found)} addresses answered")
        return
    if args.enroll:
        if not args.hub:
            sys.exit("--enroll needs --hub")
        return enroll(config, args.hub, args.enroll, args.insecure_dev)
    if not config.get("token"):
        sys.exit("Not enrolled yet. Run with --hub and --enroll first.")
    require_https(config["hub_url"], config.get("insecure_dev"))
    if args.test:
        print(json.dumps(cycle(config, send=False), indent=2))
        return
    start_listeners(config)                            # changing "listen" needs a restart
    while True:
        started = time.time()
        try:
            config = load_config()                     # credential edits apply without a restart
            results = cycle(config)
            print(f"reported {len(results)} targets, {sum(not r['ok'] for r in results)} failing, "
                  f"in {time.time() - started:.0f}s (cycle is {INTERVAL}s)", flush=True)
        except Exception as exc:
            print(f"cycle failed: {exc}", file=sys.stderr, flush=True)
        time.sleep(max(5, INTERVAL - (time.time() - started)))


if __name__ == "__main__":
    main()
