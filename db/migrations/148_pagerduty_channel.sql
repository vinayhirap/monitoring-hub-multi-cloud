-- PagerDuty as a notification channel type. Safe to re-run: MODIFY to the same ENUM is a no-op.
ALTER TABLE notification_channels MODIFY COLUMN type ENUM('email','slack','teams','webhook','pagerduty') NOT NULL;
