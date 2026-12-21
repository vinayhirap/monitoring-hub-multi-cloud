-- db/migrations/138_widen_aws_accounts_account_id.sql
--
-- aws_accounts.account_id was VARCHAR(20), sized for a 12-digit AWS account id.
-- The Azure and GCP onboarding paths store their own identifier in the same
-- column (app/api/admin/accounts.py: Azure writes the subscription id, GCP the
-- project id):
--   Azure subscription id  = 36-char GUID  (e.g. fbd03dc8-ebd4-413a-b811-2f71a052bfa6)
--   GCP project id         = up to 30 chars
-- Under MySQL strict mode every Azure onboarding INSERT therefore failed with
--   1406 (22001): Data too long for column 'account_id'
-- and the UI showed "Could not save the account -- see server logs.".
--
-- This widens the column to VARCHAR(64), NOT NULL as before. The column's
-- existing character set and collation are read from information_schema and
-- re-applied, so no collation mismatch is introduced (see 038/039). Indexes on
-- the column are kept by MODIFY.
--
-- Safe to run repeatedly / on a table that already has this width. Uses the
-- information_schema + PREPARE pattern from 055 rather than a bare ALTER.

SET @cur_len := (
  SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'account_id'
);
SET @cur_cs := (
  SELECT CHARACTER_SET_NAME FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'account_id'
);
SET @cur_co := (
  SELECT COLLATION_NAME FROM information_schema.columns
  WHERE table_schema = DATABASE() AND table_name = 'aws_accounts' AND column_name = 'account_id'
);
SET @sql := IF(@cur_len IS NOT NULL AND @cur_len < 64,
  CONCAT('ALTER TABLE aws_accounts MODIFY COLUMN account_id VARCHAR(64) CHARACTER SET ', @cur_cs, ' COLLATE ', @cur_co, ' NOT NULL'),
  'SELECT "aws_accounts.account_id already wide enough, skipping"'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
