# app/help_content/onprem.py
"""On-Prem Help sections: projects, servers, network devices and checks, the site collector, and metric tables.

Numbers come from the code that enforces them: app/threshold_defaults.py for the lines, app/help_content/host_agents
for the silent-server windows. tests/test_help_content.py ties the rest to app/api/onprem.py and collector/.
"""
from app import threshold_defaults as td

from .blocks import h, p, ul, table, note, code, link, section

MON = "Monitoring"
SERVICES = "Services and resource pages"

# (stored metric name, what people read, on by default) -- mirrors migrations 143 and 144
SERVERS = [
    ("host_cpu_percent", "CPU used", True), ("mem_used_percent", "Memory used", True),
    ("disk_used_percent", "Disk used (each mount)", True), ("host_swap_used_percent", "Swap used", True),
    ("host_disk_inodes_used_percent", "Inodes used (each mount)", True), ("host_load1", "Load (1 min)", False),
    ("host_load5", "Load (5 min)", False), ("host_load15", "Load (15 min)", False),
    ("host_mem_available_bytes", "Memory available", False), ("host_disk_read_bytes_per_s", "Disk read", False),
    ("host_disk_write_bytes_per_s", "Disk write", False), ("host_net_rx_bytes_per_s", "Network in (each interface)", False),
    ("host_net_tx_bytes_per_s", "Network out (each interface)", False), ("host_proc_count", "Processes", False),
    ("host_uptime_seconds", "Uptime", False),
]
DEVICES = [
    ("net_unreachable_pct", "Device down (0 = up, 100 = down)", True), ("net_cpu_percent", "CPU used", True),
    ("net_mem_used_percent", "Memory used", True), ("net_if_down_pct", "Port down", True),
    ("net_if_in_util_pct", "Inbound use of port speed", True), ("net_if_out_util_pct", "Outbound use of port speed", True),
    ("net_if_errors_per_min", "Errors per minute on a port", True), ("net_if_in_bps", "Traffic in", False),
    ("net_if_out_bps", "Traffic out", False), ("net_uptime_seconds", "Uptime", False),
    ("net_temp_c", "Hottest temperature sensor (°C)", True), ("net_fan_fault_pct", "Fan fault", True),
    ("net_psu_fault_pct", "Power supply fault", True), ("net_sensor_fault_pct", "Other hardware alarm", True),
    ("net_log_errors", "Device error messages in the last 15 minutes", True),
    ("net_config_changed", "Device configuration changed", True),
]
CHECKS = [
    ("check_failed_pct", "Check failed (0 = ok, 100 = failed)", True), ("check_latency_ms", "Response time (ms)", True),
    ("check_packet_loss_pct", "Ping packet loss", True),
    ("check_cert_expiring", "Certificate expiring (50 = under 30 days, 100 = under 7 days)", True),
    ("check_cert_days_left", "Certificate days left", False),
    ("net_log_errors", "Device error messages in the last 15 minutes", True),
    ("net_config_changed", "Device configuration changed", True),
]


def _line(name, on):
    d = td.DEFAULT_THRESHOLDS.get(name)
    if not on or d is None:
        return "chart only until enabled"
    w, c, cmp_ = d
    return f"warn {w:g} / crit {c:g} ({cmp_})"


def monitoring():
    return section("onprem-monitoring", "On-Prem monitoring", MON, "viewer", "hostagents.view", [
        p("On-Prem covers equipment outside AWS, Azure and GCP: your own servers, routers, switches, firewalls and the "
          "services running inside a site. No cloud credentials and no cloud API calls are involved."),
        link("Open On-Prem Monitoring", "/onprem"),
        h("What is monitored, and how"),
        table(["You want to watch", "Use", "Where to see it"], [
            ["A server (CPU, memory, disk, network)", "Host agent installed on that server", "Host Agents"],
            ["A router, switch or firewall and its ports", "Site collector using SNMP", "On-Prem Monitoring"],
            ["Whether a machine answers", "Site collector: Ping check", "On-Prem Monitoring"],
            ["Whether a database or app port is open", "Site collector: Port check (TCP)", "On-Prem Monitoring"],
            ["An internal website or API", "Site collector: Web / API check", "On-Prem Monitoring"],
        ]),
        h("Set it up, in order"),
        ul(["An administrator or editor creates the project: Account Onboarding, On-Prem tab.",
            "For servers: press Add a server on the success message, or Add host on Host Agents, pick the project and run "
            "the command on each server.",
            "For network devices and checks: install the site collector once inside the site (see On-Prem site collector).",
            "On On-Prem Monitoring press Add device or check, choose the project and type, and save.",
            "Within about a minute or two the status changes from Waiting for collector to Up or Down."], ordered=True),
        h("Creating a project"),
        table(["Field", "Meaning"], [
            ["Project name", "Required. The same name (ignoring case and punctuation) is the same project."],
            ["Site or location", "Required. Shown where other clouds show a region."],
            ["Environment", "PROD or NON-PROD."],
            ["Owner team", "Required in the form."],
            ["Description", "Optional."],
        ]),
        h("Types of target"),
        table(["Type", "Address", "Port", "Fails when"], [
            ["Router / switch / firewall", "Management IP or hostname", "SNMP port, 161 if empty", "It does not answer SNMP"],
            ["Ping check", "IP or hostname", "-", "All 4 pings are lost"],
            ["Port check (database, app)", "IP or hostname", "Required", "The connection does not open within 5 seconds"],
            ["Web / API check", "Full http:// or https:// URL", "In the URL", "No answer within 10 seconds, or status 400 and above"],
        ]),
        ul(["Redirects are not followed: the first response is the one judged.",
            "A URL containing a username or password, and link-local addresses (169.254.x.x, fe80:), are refused.",
            "Names are unique inside a project. A project holds at most 500 devices and checks. The type cannot be changed "
            "after saving: delete and add again.",
            "View needs hostagents.view; add, edit and delete need hostagents.manage. You only see projects you have access to."]),
        h("Reading the list"),
        table(["Status", "Meaning"], [
            ["Up / Down", "The result of the last check. A Down row shows the error."],
            ["No recent data", "Nothing received for more than 3 minutes: the collector or its network path may be down."],
            ["Waiting for collector", "Added but not checked yet."],
            ["Paused", "Monitor this is unticked."],
        ]),
        ul(["The page refreshes every 30 seconds; the collector reports every minute.",
            "Ports (n) opens the port table: state (Up, Down, Not connected), traffic in and out, percentage of port speed "
            "used and errors per minute. Charts opens the history graphs.",
            "Not connected means the port has never been seen up, so it never alerts. A port that was up and goes down does.",
            "A port deliberately shut on the device is not an outage: its readings are dropped and its open alerts are "
            "resolved automatically."]),
        note("Pausing or deleting a target removes its history charts and resolves its open alerts.", "warn"),
        h("Alerts and topology"),
        ul(["Default lines are on as soon as a target is added. Change them in Settings, Metric Thresholds.",
            "Device and check readings are evaluated on the 2-minute tick.",
            "Alerts, maintenance windows, escalation and notification channels work as for cloud resources.",
            "If the collector itself stops, it shows as a silent host on Host Agents and raises that alert.",
            "Clicking a resource in Topology opens that resource."]),
        link("Default lines: network devices", "#svc-onprem-netdevice"),
        link("Default lines: service checks", "#svc-onprem-netcheck"),
        link("Host agents", "#host-agents"),
    ], "Servers, network devices, ports and checks inside your own sites")


def collector():
    return section("onprem-collector", "On-Prem site collector (install and SNMP)", MON, "editor", "hostagents.manage", [
        p("The collector is one small program on one Linux server inside the site. It polls your devices and checks every "
          "60 seconds and sends the results to this hub. It only calls out; it opens no port."),
        h("Install"),
        ul(["Pick a Linux server with apt or dnf that can reach the devices and can reach this hub.",
            "On On-Prem Monitoring, open Setup guide, choose the project and press Create install command. The command "
            "works once, for 24 hours.",
            "Run it on that server. It installs the SNMP and ping tools, creates the cloudops-collector service account "
            "and starts a systemd service."], ordered=True),
        code("curl -fsSL https://<hub>/api/onprem/collector/install.sh -o install.sh\n"
             "sudo bash install.sh --hub https://<hub> --key cak_..."),
        ul(["No direct route to the hub: add --proxy http://relay.internal:3128. Checks inside the site never go through the proxy.",
            "A plain http hub needs --insecure-dev. Use that on test systems only.",
            "Running the installer again with a new key replaces the old key."]),
        h("SNMP login for routers and switches"),
        p("Ask the network team for read-only SNMPv3 limited to the collector's IP. The login is typed into "
          "/etc/cloudops-collector/config.json on the collector, in a profile named default or any name you choose. "
          "Passwords are never entered in CloudOps and never reach the hub."),
        code("sudo -u cloudops-collector python3 /opt/cloudops-collector/cloudops_collector.py --test\n"
             "journalctl -u cloudops-collector -f"),
        table(["Option in config.json", "Effect"], [
            ["profiles", "Named SNMP logins. The device's SNMP login profile picks one."],
            ["version 2c with community", "For old devices. Not encrypted."],
            ["ports (inside a profile)", "Pattern that limits which ports are watched, for example ^Gi"],
            ["allowed_networks", "SNMP logins are sent only to these networks. Default: private and loopback ranges."],
            ["ca_file", "Your own certificate authority, for internal HTTPS checks."],
        ]),
        note("A device with a public IP address is refused until its network is added to allowed_networks. This stops "
             "anyone who can add a device from having the SNMP password sent to their own machine.", "warn"),
        h("Firewall rules"),
        table(["From", "To", "Port"], [
            ["Collector", "Routers and switches", "UDP 161"],
            ["Collector", "Checked servers", "Ping and the checked ports"],
            ["Collector and servers", "This hub", "TCP 443"],
        ]),
        h("Limits"),
        p("Up to 128 ports are read per device. Device memory is read from Cisco only. Temperature, power, traffic flows "
          "and device logs are not collected."),
        h("When something is wrong"),
        table(["What you see", "What to check"], [
            ["The page says it is turned off", "HOST_AGENT_ENABLED=true in the hub .env, then restart."],
            ["Waiting for collector", "The service is running and the target is in the same project as the collector's key."],
            ["credential profile is not in the collector config", "The profile name on the device does not match config.json."],
            ["address is outside allowed_networks", "Add the device network to allowed_networks."],
            ["Device Down but it pings", "SNMP is off, the login is wrong, or UDP 161 is blocked."],
        ]),
        link("On-Prem monitoring", "#onprem-monitoring"),
    ], "Install the collector, configure SNMP, open the firewall")


def _metrics_section(key, title, rows, summary):
    return section(f"svc-onprem-{key}", f"On-Prem: {title}", SERVICES, "viewer", "metrics.view", [
        p("Reported about every 60 seconds by the host agent or the site collector. No cloud call is made."),
        table(["Metric", "What it is", "Default threshold"], [[n, label, _line(n, on)] for n, label, on in rows]),
        link("On-Prem monitoring", "#onprem-monitoring"),
        link("Thresholds", "#thresholds"),
    ], summary)


def service_sections():
    return [
        _metrics_section("host", "Servers", SERVERS, "Server readings and default lines"),
        _metrics_section("netdevice", "Network devices", DEVICES, "Router, switch and firewall readings"),
        _metrics_section("netcheck", "Service checks", CHECKS, "Ping, port and web check readings"),
    ]
