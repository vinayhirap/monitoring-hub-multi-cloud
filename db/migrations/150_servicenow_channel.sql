-- ServiceNow as a notification channel type. Safe to re-run.
ALTER TABLE notification_channels
    MODIFY COLUMN type ENUM('email','slack','teams','webhook','pagerduty','servicenow') NOT NULL;
