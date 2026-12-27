#!/usr/bin/env bash
# Installs the CloudOps site collector on one Linux server inside the on-prem site.
#   sudo bash install.sh --hub https://hub.example.com --key cak_... [--proxy http://relay:3128] [--insecure-dev]
set -euo pipefail
HUB="" KEY="" PROXY="" INSECURE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --hub) HUB="$2"; shift 2 ;;
    --key) KEY="$2"; shift 2 ;;
    --proxy) PROXY="$2"; shift 2 ;;
    --insecure-dev) INSECURE="--insecure-dev"; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -n "$HUB" ] && [ -n "$KEY" ] || { echo "--hub and --key are required" >&2; exit 2; }
if [ -n "$PROXY" ]; then export HTTPS_PROXY="$PROXY" https_proxy="$PROXY" HTTP_PROXY="$PROXY" http_proxy="$PROXY"; fi

if ! command -v snmpbulkwalk >/dev/null || ! command -v ping >/dev/null || ! command -v python3 >/dev/null; then
  if command -v apt-get >/dev/null; then apt-get update -q && apt-get install -y -q snmp iputils-ping python3
  elif command -v dnf >/dev/null; then dnf install -y net-snmp-utils iputils python3
  else echo "install python3, net-snmp tools and ping, then run again" >&2; exit 1; fi
fi

# For SNMP traps and config backup. Debian starts its own snmptrapd on install: stop it only if we installed it.
if ! command -v snmptrapd >/dev/null || ! command -v ssh >/dev/null; then
  HAD_TRAPD=$(command -v snmptrapd || true)
  if command -v apt-get >/dev/null; then apt-get update -q && apt-get install -y -q snmptrapd openssh-client
  elif command -v dnf >/dev/null; then dnf install -y net-snmp openssh-clients; fi
  if [ -z "$HAD_TRAPD" ]; then systemctl disable --now snmptrapd.socket snmptrapd.service >/dev/null 2>&1 || true; fi
fi

id cloudops-collector >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cloudops-collector
install -d -m 0755 /opt/cloudops-collector
curl -fsSL "${HUB%/}/api/onprem/collector/cloudops_collector.py" -o /opt/cloudops-collector/cloudops_collector.py
chmod 0644 /opt/cloudops-collector/cloudops_collector.py
install -d -m 0700 -o cloudops-collector -g cloudops-collector /etc/cloudops-collector
runuser -u cloudops-collector -- env ${PROXY:+HTTPS_PROXY="$PROXY"} \
  python3 /opt/cloudops-collector/cloudops_collector.py --hub "$HUB" --enroll "$KEY" $INSECURE

cat > /etc/systemd/system/cloudops-collector.service <<UNIT
[Unit]
Description=CloudOps on-prem site collector
After=network-online.target
Wants=network-online.target

[Service]
User=cloudops-collector
ExecStart=/usr/bin/python3 /opt/cloudops-collector/cloudops_collector.py
Restart=always
RestartSec=10
AmbientCapabilities=CAP_NET_RAW CAP_NET_BIND_SERVICE
StateDirectory=cloudops-collector
StateDirectoryMode=0700
ProtectSystem=full
ProtectHome=true
PrivateTmp=true
${PROXY:+Environment=HTTPS_PROXY=$PROXY}

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable cloudops-collector
systemctl restart cloudops-collector      # restart, so running the installer again applies the new key
echo "Collector running. SNMP login: /etc/cloudops-collector/config.json   Logs: journalctl -u cloudops-collector -f"
