-- NetFlow / IPFIX top conversations, and a parent device for on-prem Host Agent servers. Safe to re-run.
CREATE TABLE IF NOT EXISTS onprem_flows (
    id             BIGINT AUTO_INCREMENT PRIMARY KEY,
    aws_account_id INT NOT NULL,
    target_id      BIGINT NOT NULL,
    received_at    DATETIME NOT NULL,
    src            VARCHAR(45) NOT NULL,
    dst            VARCHAR(45) NOT NULL,
    protocol       SMALLINT NOT NULL,
    port           INT NOT NULL,
    bytes          BIGINT NOT NULL,
    KEY idx_onprem_flows_target (target_id, received_at),
    KEY idx_onprem_flows_time (received_at)
);
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = 'host_agents' AND COLUMN_NAME = 'onprem_parent_id');
SET @s := IF(@c = 0, 'ALTER TABLE host_agents ADD COLUMN onprem_parent_id BIGINT NULL',
             'SELECT "onprem_parent_id exists"');
PREPARE stmt FROM @s; EXECUTE stmt; DEALLOCATE PREPARE stmt;
