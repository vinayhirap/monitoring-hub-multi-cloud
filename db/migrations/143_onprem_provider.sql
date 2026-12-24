-- On-Prem as a fourth provider. An on-prem "account" is a project/site whose servers report through the host agent.
-- Safe to re-run: MODIFY to the same ENUM is a no-op and the catalog rows use INSERT IGNORE.

ALTER TABLE aws_accounts         MODIFY COLUMN provider ENUM('aws','azure','gcp','onprem') NOT NULL DEFAULT 'aws';
ALTER TABLE metric_catalog       MODIFY COLUMN provider ENUM('aws','azure','gcp','onprem') NOT NULL DEFAULT 'aws';
ALTER TABLE access_scopes        MODIFY COLUMN cloud    ENUM('aws','azure','gcp','onprem') NOT NULL;
ALTER TABLE group_policies       MODIFY COLUMN cloud    ENUM('aws','azure','gcp','onprem') NOT NULL;
ALTER TABLE rbac_scopes          MODIFY COLUMN cloud    ENUM('aws','azure','gcp','onprem') NULL;
ALTER TABLE rbac_service_catalog MODIFY COLUMN cloud    ENUM('aws','azure','gcp','onprem') NOT NULL;

INSERT IGNORE INTO rbac_service_catalog (cloud, service_key, display_name, category)
VALUES ('onprem', 'host', 'Servers', 'core');

-- Host agent signals for on-prem accounts. is_default = 1 rows are selected and alerting from the moment a
-- project is onboarded; the rest are chart-only until someone enables them in Settings.
INSERT IGNORE INTO metric_catalog
    (service, namespace, display_service, metric_name, statistic, unit, default_interval, category, description,
     is_default, enabled, provider)
VALUES
  ('host','HostAgent','Servers','host_cpu_percent','Average','Percent',60,'core','CPU utilization reported by the host agent',1,1,'onprem'),
  ('host','HostAgent','Servers','mem_used_percent','Average','Percent',60,'core','Memory in use',1,1,'onprem'),
  ('host','HostAgent','Servers','disk_used_percent','Average','Percent',60,'core','Disk space in use per mount',1,1,'onprem'),
  ('host','HostAgent','Servers','host_swap_used_percent','Average','Percent',60,'core','Swap space in use',1,1,'onprem'),
  ('host','HostAgent','Servers','host_disk_inodes_used_percent','Average','Percent',60,'core','Inodes in use per mount',1,1,'onprem'),
  ('host','HostAgent','Servers','host_load1','Average','Count',60,'core','1-minute load average',0,1,'onprem'),
  ('host','HostAgent','Servers','host_load5','Average','Count',60,'core','5-minute load average',0,1,'onprem'),
  ('host','HostAgent','Servers','host_load15','Average','Count',60,'core','15-minute load average',0,1,'onprem'),
  ('host','HostAgent','Servers','host_mem_available_bytes','Average','Bytes',60,'core','Memory available to new processes',0,1,'onprem'),
  ('host','HostAgent','Servers','host_disk_read_bytes_per_s','Average','Bytes/Second',60,'core','Disk read throughput',0,1,'onprem'),
  ('host','HostAgent','Servers','host_disk_write_bytes_per_s','Average','Bytes/Second',60,'core','Disk write throughput',0,1,'onprem'),
  ('host','HostAgent','Servers','host_net_rx_bytes_per_s','Average','Bytes/Second',60,'core','Network receive rate per interface',0,1,'onprem'),
  ('host','HostAgent','Servers','host_net_tx_bytes_per_s','Average','Bytes/Second',60,'core','Network transmit rate per interface',0,1,'onprem'),
  ('host','HostAgent','Servers','host_proc_count','Average','Count',60,'core','Number of processes',0,1,'onprem'),
  ('host','HostAgent','Servers','host_uptime_seconds','Average','Seconds',60,'core','Seconds since boot',0,1,'onprem');
