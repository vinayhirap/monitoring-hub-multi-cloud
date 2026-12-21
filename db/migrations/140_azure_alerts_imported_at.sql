-- Marks that an Azure account's Monitor alert rules were copied into thresholds (once only).
SET @has := (SELECT COUNT(*) FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'azure_alerts_imported_at');
SET @sql := IF(@has = 0, 'ALTER TABLE aws_accounts ADD COLUMN azure_alerts_imported_at DATETIME NULL', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
