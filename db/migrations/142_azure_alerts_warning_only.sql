-- Re-run the Azure alert import so warning-level rules stop being stored as critical.
UPDATE aws_accounts SET azure_alerts_imported_at = NULL WHERE provider = 'azure';
