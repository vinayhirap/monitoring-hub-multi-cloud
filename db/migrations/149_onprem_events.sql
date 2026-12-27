-- Device logs (syslog / SNMP traps) and config-change notes sent by the collector. Safe to re-run.
CREATE TABLE IF NOT EXISTS onprem_events (
    id             BIGINT AUTO_INCREMENT PRIMARY KEY,
    aws_account_id INT NOT NULL,
    target_id      BIGINT NOT NULL,
    received_at    DATETIME NOT NULL,
    source         VARCHAR(10) NOT NULL,
    severity       TINYINT NOT NULL,
    message        VARCHAR(500) NOT NULL,
    KEY idx_onprem_events_target (target_id, received_at)
);
