-- Subnet scans asked for on the page, and a warning when a device configuration changes. Safe to re-run.
CREATE TABLE IF NOT EXISTS onprem_scans (
    id             BIGINT AUTO_INCREMENT PRIMARY KEY,
    aws_account_id INT NOT NULL,
    host_agent_id  BIGINT NULL,
    cidr           VARCHAR(18) NOT NULL,
    status         VARCHAR(10) NOT NULL,
    error          VARCHAR(250) NULL,
    found_json     MEDIUMTEXT NULL,
    requested_at   DATETIME NOT NULL,
    finished_at    DATETIME NULL,
    KEY idx_onprem_scans_account (aws_account_id, status)
);

INSERT IGNORE INTO metric_catalog
    (service, namespace, display_service, metric_name, statistic, unit, default_interval, category, description,
     is_default, enabled, provider)
VALUES
  ('netdevice','HostAgent','Network Devices','net_config_changed','Average','Count',60,'core','The saved device configuration changed in the last 30 minutes',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','net_config_changed','Average','Count',60,'core','The saved device configuration changed in the last 30 minutes',1,1,'onprem');

INSERT IGNORE INTO account_metric_selections (aws_account_id, metric_id, enabled, source)
SELECT ams.aws_account_id, added.id, MAX(ams.enabled), MAX(ams.source)
FROM account_metric_selections ams
JOIN metric_catalog have ON have.id = ams.metric_id AND have.provider = 'onprem'
     AND have.service IN ('netdevice','netcheck')
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = have.service
     AND added.metric_name = 'net_config_changed'
GROUP BY ams.aws_account_id, added.id;

INSERT IGNORE INTO thresholds (aws_account_id, resource_type, metric_id, warning_value, critical_value,
                               comparison, evaluation_period, enabled)
SELECT t.aws_account_id, t.resource_type, added.id, 0, 1000000, '>', MIN(t.evaluation_period), MAX(t.enabled)
FROM thresholds t
JOIN metric_catalog have ON have.id = t.metric_id AND have.provider = 'onprem'
     AND have.service IN ('netdevice','netcheck')
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = have.service
     AND added.metric_name = 'net_config_changed'
GROUP BY t.aws_account_id, t.resource_type, added.id;
