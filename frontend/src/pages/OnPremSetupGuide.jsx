// Setup steps shown to users. Commands use this hub's own address so they can be copied as they are.
import { useState } from "react";
import { createEnrollmentKey } from "../api/hostAgents";

function Code({ children }) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(children);
      setCopied(true); setTimeout(() => setCopied(false), 2000);
    } catch { /* clipboard is unavailable over http: the text stays selectable */ }
  }
  return (
    <div className="op-code">
      <pre tabIndex={0}>{children}</pre>
      {window.isSecureContext && <button type="button" className="ui-btn" onClick={copy}>{copied ? "Copied" : "Copy"}</button>}
    </div>
  );
}

// Creates the one-time key here, so nobody has to dig it out of the "Add server" dialog.
function CollectorCommand({ projects, canManage }) {
  const [project, setProject] = useState("");
  const [command, setCommand] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const hub = window.location.origin;
  const insecure = window.location.protocol === "http:" ? " --insecure-dev" : "";

  if (!canManage) return <p>An administrator can create the install command here.</p>;
  if (!projects.length) return <p>Create an on-prem project first.</p>;

  async function create() {
    setBusy(true); setError(""); setCommand("");
    try {
      const id = Number(project || projects[0].id);
      const { key } = await createEnrollmentKey({ aws_account_id: id, label: "Site collector", max_uses: 1, expires_in_hours: 24 });
      setCommand(`curl -fsSL ${hub}/api/onprem/collector/install.sh -o install.sh\nsudo bash install.sh --hub ${hub} --key ${key}${insecure}`);
    } catch (e) {
      setError(e.detail || e.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <div className="op-pick">
        <select className="ui-input" aria-label="Project for the collector" value={project || String(projects[0].id)}
          onChange={e => { setProject(e.target.value); setCommand(""); }}>
          {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <button type="button" className="ui-btn ui-btn-primary" disabled={busy} onClick={create}>
          {busy ? "Creating…" : "Create install command"}
        </button>
      </div>
      {error && <p className="op-note is-crit" role="alert">{error}</p>}
      {command && <><Code>{command}</Code><p>Works once, for 24 hours. Do not paste it into tickets or chat.</p></>}
    </>
  );
}

export default function OnPremSetupGuide({ projects, canManage }) {
  return (
    <div className="op-guide">
      {window.location.protocol === "http:" && <p className="op-note is-warn">This hub is opened over http. Use HTTPS before connecting production sites.</p>}

      <details><summary>Monitor servers</summary>
        <p>Open Host Agents, choose Add server, pick the project and run the command shown on that server.</p>
      </details>

      <details><summary>Monitor network devices, ports and websites</summary>
        <p>Install the collector on one small Linux server inside the site that can reach what you want to monitor.</p>
        <CollectorCommand projects={projects} canManage={canManage} />
        <p>Add <code>--proxy http://relay.internal:3128</code> only if that server has no direct route to this hub.</p>
      </details>

      <details><summary>Router and switch login (SNMP)</summary>
        <p>1. Ask your network team to enable read-only SNMPv3 for the collector&apos;s IP. Cisco IOS example:</p>
        <Code>{`ip access-list standard CLOUDOPS
 permit 10.20.0.50
snmp-server view CLOUDOPS iso included
snmp-server group CLOUDOPSRO v3 priv read CLOUDOPS access CLOUDOPS
snmp-server user cloudops CLOUDOPSRO v3 auth sha AUTH_PASSWORD priv aes 128 PRIV_PASSWORD`}</Code>
        <p>2. On the collector, enter the same login in the <code>default</code> profile in <code>/etc/cloudops-collector/config.json</code>.
          Then check it:</p>
        <Code>{`sudo -u cloudops-collector python3 /opt/cloudops-collector/cloudops_collector.py --test`}</Code>
        <details><summary>Other options</summary>
          <p>Add more profiles for other logins and pick the profile on the device. Old devices can use
            {" "}<code>{`{ "version": "2c", "community": "..." }`}</code> (not encrypted). <code>{`"ports": "^Gi"`}</code> in a
            profile watches only matching ports. For internal HTTPS sites with their own certificate, set
            {" "}<code>{`"ca_file": "/etc/cloudops-collector/ca.pem"`}</code> at the top level of the file.</p>
        </details>
      </details>

      <details><summary>Device logs, SNMP traps and traffic</summary>
        <p>Add <code>listen</code> to <code>/etc/cloudops-collector/config.json</code>, restart the collector, then point the
          device at the collector. Only devices you monitor are accepted.</p>
        <Code>{`"listen": {"syslog_port": 514, "trap_port": 162, "netflow_port": 2055, "sflow_port": 6343}`}</Code>
        <Code>{`sudo systemctl restart cloudops-collector`}</Code>
        <p>Keep only the ports you need. SNMPv3 traps also need each device&apos;s engine ID and passwords:</p>
        <Code>{`"trap_users": [{"engine_id": "0x80001F88...", "username": "ops",
                 "auth_password": "...", "priv_password": "..."}]`}</Code>
        <p><code>trap_users</code> goes inside <code>listen</code>. sFlow and sampled traffic figures are estimates.</p>
      </details>

      <details><summary>Configuration backup</summary>
        <p>1. Create a key on the collector and give the public half to a read-only user on the device.</p>
        <Code>{`sudo ssh-keygen -t rsa -b 4096 -N '' -f /etc/cloudops-collector/backup_key
sudo chown cloudops-collector: /etc/cloudops-collector/backup_key*`}</Code>
        <p>2. Name each device, by the same address you monitor it with, in the config file and restart.</p>
        <Code>{`"config_backup": {"devices": {"10.20.0.2": {"user": "backup", "command": "show running-config"}}}`}</Code>
        <p>Use <code>show full-configuration</code> on Fortinet and <code>show configuration</code> on Juniper. Configs are
          kept on the collector only, because they hold passwords. To see the last change:</p>
        <Code>{`sudo python3 /opt/cloudops-collector/cloudops_collector.py --config-diff 10.20.0.2`}</Code>
      </details>

      <details><summary>Update or check the collector</summary>
        <Code>{`sudo curl -fsSL ${window.location.origin}/api/onprem/collector/cloudops_collector.py -o /opt/cloudops-collector/cloudops_collector.py
sudo systemctl restart cloudops-collector
journalctl -u cloudops-collector -n 30`}</Code>
        <p>The log shows how long each round takes. It should stay well under 60 seconds.</p>
      </details>

      <details><summary>Firewall rules</summary>
        <table className="op-guide-table"><thead><tr><th>From</th><th>To</th><th>Port</th></tr></thead><tbody>
          <tr><td>Collector</td><td>Routers and switches</td><td>UDP 161</td></tr>
          <tr><td>Collector</td><td>Checked servers</td><td>Ping and the checked ports</td></tr>
          <tr><td>Collector and servers</td><td>This hub</td><td>TCP 443</td></tr>
          <tr><td>Routers and switches</td><td>Collector (only if used)</td><td>UDP 514, 162, 2055, 6343</td></tr>
        </tbody></table>
      </details>

      <details><summary>What raises an alert</summary>
        <p>Down device or check, port down, port use over 80%, over 10 errors a minute, CPU or memory over 80%, response over
          1 second, packet loss over 20%, certificate expiring within 30 days, temperature over 75°C, a failed fan or power
          supply, device error messages and a changed configuration. Change these in Settings. Hardware readings depend
          on what the device offers over SNMP.</p>
      </details>
    </div>
  );
}
