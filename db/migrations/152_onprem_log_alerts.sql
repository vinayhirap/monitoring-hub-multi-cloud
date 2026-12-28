-- Alerts from device error messages. Safe to re-run.
INSERT IGNORE INTO metric_catalog
    (service, namespace, display_service, metric_name, statistic, unit, default_interval, category, description,
     is_default, enabled, provider)
VALUES
  ('netdevice','HostAgent','Network Devices','net_log_errors','Average','Count',60,'core','Error messages from the device (syslog, traps, config backup) in the last 15 minutes',1,1,'onprem'),
  ('netcheck','HostAgent','Service Checks','net_log_errors','Average','Count',60,'core','Error messages from the device (syslog, traps, config backup) in the last 15 minutes',1,1,'onprem');

-- Projects that already monitor these get the new metric, following what they already have switched on.
INSERT IGNORE INTO account_metric_selections (aws_account_id, metric_id, enabled, source)
SELECT ams.aws_account_id, added.id, MAX(ams.enabled), MAX(ams.source)
FROM account_metric_selections ams
JOIN metric_catalog have ON have.id = ams.metric_id AND have.provider = 'onprem'
     AND have.service IN ('netdevice','netcheck')
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = have.service
     AND added.metric_name = 'net_log_errors'
GROUP BY ams.aws_account_id, added.id;

INSERT IGNORE INTO thresholds (aws_account_id, resource_type, metric_id, warning_value, critical_value,
                               comparison, evaluation_period, enabled)
SELECT t.aws_account_id, t.resource_type, added.id, 0, 9, '>', MIN(t.evaluation_period), MAX(t.enabled)
FROM thresholds t
JOIN metric_catalog have ON have.id = t.metric_id AND have.provider = 'onprem'
     AND have.service IN ('netdevice','netcheck')
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = have.service
     AND added.metric_name = 'net_log_errors'
GROUP BY t.aws_account_id, t.resource_type, added.id;
