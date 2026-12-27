-- On-prem hardware health. Safe to re-run.
INSERT IGNORE INTO metric_catalog
    (service, namespace, display_service, metric_name, statistic, unit, default_interval, category, description,
     is_default, enabled, provider)
VALUES
  ('netdevice','HostAgent','Network Devices','net_temp_c','Average','Count',60,'core','Hottest temperature sensor in degrees Celsius',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_fan_fault_pct','Average','Percent',60,'core','A fan has failed (100 = fault)',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_psu_fault_pct','Average','Percent',60,'core','A power supply has failed (100 = fault)',1,1,'onprem'),
  ('netdevice','HostAgent','Network Devices','net_sensor_fault_pct','Average','Percent',60,'core','Another hardware alarm (100 = fault)',1,1,'onprem');

-- Projects that already monitor network devices get the new metrics, following their CPU setting.
INSERT IGNORE INTO account_metric_selections (aws_account_id, metric_id, enabled, source)
SELECT ams.aws_account_id, added.id, ams.enabled, ams.source
FROM account_metric_selections ams
JOIN metric_catalog cpu ON cpu.id = ams.metric_id AND cpu.provider = 'onprem' AND cpu.service = 'netdevice'
     AND cpu.metric_name = 'net_cpu_percent'
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = 'netdevice'
     AND added.metric_name IN ('net_temp_c','net_fan_fault_pct','net_psu_fault_pct','net_sensor_fault_pct');

INSERT IGNORE INTO thresholds (aws_account_id, resource_type, metric_id, warning_value, critical_value,
                               comparison, evaluation_period, enabled)
SELECT t.aws_account_id, t.resource_type, added.id,
       IF(added.metric_name = 'net_temp_c', 75, 50), IF(added.metric_name = 'net_temp_c', 85, 90),
       '>', t.evaluation_period, t.enabled
FROM thresholds t
JOIN metric_catalog cpu ON cpu.id = t.metric_id AND cpu.provider = 'onprem' AND cpu.service = 'netdevice'
     AND cpu.metric_name = 'net_cpu_percent'
JOIN metric_catalog added ON added.provider = 'onprem' AND added.service = 'netdevice'
     AND added.metric_name IN ('net_temp_c','net_fan_fault_pct','net_psu_fault_pct','net_sensor_fault_pct');
