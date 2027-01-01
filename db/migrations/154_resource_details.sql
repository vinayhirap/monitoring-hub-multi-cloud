-- 154: what the cloud itself says about each resource (status, size/configuration, creation date, real tags).
-- Filled by app/inventory_details.py after every discovery run; read by the Resources page and the reports.
CREATE TABLE IF NOT EXISTS resource_details (
    aws_account_id BIGINT       NOT NULL,
    resource_type  VARCHAR(50)  NOT NULL,
    resource_id    VARCHAR(500) NOT NULL,
    details        JSON         NOT NULL,
    updated_at     DATETIME     NOT NULL,
    PRIMARY KEY (aws_account_id, resource_type, resource_id)
);
