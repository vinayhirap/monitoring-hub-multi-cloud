-- On-prem network map: what each device reports as connected to it (LLDP / CDP). Safe to re-run.
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = 'onprem_targets' AND COLUMN_NAME = 'neighbors_json');
SET @s := IF(@c = 0, 'ALTER TABLE onprem_targets ADD COLUMN neighbors_json TEXT NULL',
             'SELECT "neighbors_json exists"');
PREPARE stmt FROM @s; EXECUTE stmt; DEALLOCATE PREPARE stmt;
