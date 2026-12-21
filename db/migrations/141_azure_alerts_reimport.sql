-- Re-run the one-time Azure alert import now that more metrics and Total rules are supported.
UPDATE aws_accounts SET azure_alerts_imported_at = NULL WHERE provider = 'azure';
