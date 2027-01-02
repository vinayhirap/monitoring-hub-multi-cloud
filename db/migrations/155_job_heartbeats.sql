-- 155: one row per background job, written by app/collector/heartbeat.py and read by /api/health/detail.
-- All times are UTC. Safe to drop: it holds no history and is rebuilt as jobs run.
CREATE TABLE IF NOT EXISTS job_heartbeats (
    job_name             VARCHAR(60)  NOT NULL,
    registered_at        DATETIME     NOT NULL,
    last_started_at      DATETIME     NULL,
    last_finished_at     DATETIME     NULL,
    last_success_at      DATETIME     NULL,
    last_status          VARCHAR(10)  NULL,
    last_error_type      VARCHAR(100) NULL,
    last_error           VARCHAR(500) NULL,
    last_error_at        DATETIME     NULL,
    last_duration_ms     INT UNSIGNED NULL,
    consecutive_failures INT UNSIGNED NOT NULL DEFAULT 0,
    host                 VARCHAR(100) NULL,
    PRIMARY KEY (job_name)
);
