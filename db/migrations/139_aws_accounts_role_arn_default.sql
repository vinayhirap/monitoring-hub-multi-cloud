-- db/migrations/139_aws_accounts_role_arn_default.sql
--
-- aws_accounts.role_arn is VARCHAR(255) NOT NULL with no default. The Azure and
-- GCP onboarding INSERTs (app/api/admin/accounts.py: _add_azure_account,
-- _add_gcp_account) do not list role_arn, because an IAM role ARN is an AWS-only
-- concept. Under MySQL strict mode every Azure/GCP onboarding INSERT therefore
-- failed with
--   1364 (HY000): Field 'role_arn' doesn't have a default value
-- and the UI showed "Could not save the account -- see server logs.".
-- (Found live on prod right after 138 fixed the account_id width.)
--
-- The AWS path already stores an EMPTY STRING when an account has no role ARN
-- (static-key accounts: "role_arn = ''"), so '' is the established "no role"
-- value. This gives the column DEFAULT '' and keeps it NOT NULL, which makes the
-- Azure and GCP inserts valid without touching any AWS behaviour or any
-- existing row.
--
-- The column's existing character set and collation are read from
-- information_schema and re-applied, so no collation mismatch is introduced
-- (see 038/039). Safe to run repeatedly: it only acts while the column still
-- has no default. Same information_schema + PREPARE pattern as 055 and 138.

SET @has_default := (
  SELECT COLUMN_DEFAULT IS NOT NULL FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'role_arn'
);
SET @cur_cs := (
  SELECT CHARACTER_SET_NAME FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'role_arn'
);
SET @cur_co := (
  SELECT COLLATION_NAME FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'role_arn'
);
SET @sql := IF(@has_default = 0,
  CONCAT('ALTER TABLE aws_accounts MODIFY COLUMN role_arn VARCHAR(255) CHARACTER SET ', @cur_cs, ' COLLATE ', @cur_co, " NOT NULL DEFAULT ''"),
  'SELECT "aws_accounts.role_arn already has a default, skipping"'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
