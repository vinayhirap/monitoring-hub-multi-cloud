-- On-prem network devices (SNMP) and service checks (ping / TCP / HTTP), polled by a site collector.
-- Device credentials are NOT stored here: they stay in the collector's config file inside the site.
CREATE TABLE IF NOT EXISTS onprem_targets (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    aws_account_id     BIGINT       NOT NULL,
    kind               ENUM('snmp','ping','tcp','http') NOT NULL,
    name               VARCHAR(100) NOT NULL,
    address            VARCHAR(255) NOT NULL,
    port               INT          NULL,
    credential_profile VARCHAR(50)  NULL,
    enabled            TINYINT(1)   NOT NULL DEFAULT 1,
    last_ok            TINYINT(1)   NULL,
    last_error         VARCHAR(255) NULL,
    last_checked_at    DATETIME     NULL,
    info               VARCHAR(255) NULL,
    ports_json         MEDIUMTEXT   NULL,
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_onprem_target (aws_account_id, name)
);

INSERT IGNORE INTO rbac_service_catalog (cloud, service_key, display_name, category) VALUES
  ('onprem', 'netdevice', 'Network Devices', 'core'),
  ('onprem', 'netcheck',  'Service Checks',  'core');

INSERT IGNORE INTO metric_catalog
    (service, namespace, display_service, metric_name, statistic, unit, default_interval, category, description,
     is_default, enabled, provider)
VALUES
  ('netdevice','HostAgent','Network Devices','net_unreachable_pct','Average','Percent',60,'core','Device did not answer SNMP (0 = up, 100 = down)',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_cpu_percent','Average','Percent',60,'core','Device CPU utilization',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_mem_used_percent','Average','Percent',60,'core','Device memory in use',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_uptime_seconds','Average','Seconds',60,'core','Seconds since the device restarted',0,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_down_pct','Average','Percent',60,'core','Port that was up is now down (100 = down)',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_in_util_pct','Average','Percent',60,'core','Inbound use of port speed',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_out_util_pct','Average','Percent',60,'core','Outbound use of port speed',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_errors_per_min','Average','Count',60,'core','Interface errors per minute',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_in_bps','Average','Bits/Second',60,'core','Inbound traffic',0,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_if_out_bps','Average','Bits/Second',60,'core','Outbound traffic',0,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','check_failed_pct','Average','Percent',60,'core','Check failed (0 = ok, 100 = failed)',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','check_latency_ms','Average','Milliseconds',60,'core','Response time',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','check_packet_loss_pct','Average','Percent',60,'core','Ping packet loss',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','check_cert_expiring','Average','Percent',60,'core','HTTPS certificate expires within 30 days (50) or 7 days (100)',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','check_cert_days_left','Average','Count',60,'core','Days until the HTTPS certificate expires',0,1,'onprem');
