-- On-prem parent device: alerts behind a device that is down are silenced (app/collector/maintenance.py).
-- Safe to re-run.
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = 'onprem_targets' AND COLUMN_NAME = 'parent_id');
SET @s := IF(@c = 0, 'ALTER TABLE onprem_targets ADD COLUMN parent_id BIGINT NULL', 'SELECT "parent_id exists"');
PREPARE stmt FROM @s; EXECUTE stmt; DEALLOCATE PREPARE stmt;
