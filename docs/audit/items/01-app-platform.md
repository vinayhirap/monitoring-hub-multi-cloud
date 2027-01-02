# 01. App platform: work list

Rule: no change may disturb current collection, alerting or the numbers shown.
Take a before/after snapshot on prod for each step.

- [x] 0. Remove unused modules (cloudwatch.py, discovery_ec2.py, ec2_cpu_collector.py)
- [x] A. Heartbeat for every background job, shown in health detail
- [ ] B. External "I'm alive" ping, sent only while jobs are healthy
      (built: app/collector/external_ping.py, HEALTHCHECK_PING_URL; on dev with no URL set; waiting for prod)
- [ ] C. DB pool waits briefly, then returns 503
      (built: app/db.py, app/errors.py; waiting for dev and prod check)
- [x] D. CI runs tests and the frontend build
- [x] E. Safe redeploy, no VictoriaMetrics check, nightly DB backup (scripts/db_backup.sh)
- [ ] F. WebSocket fixes and Redis status in health
      (built: app/main.py, app/ws/, api/health.py, useWebSocket.js; waiting for dev and prod check)
- [ ] Later: one deploy script with rollback; repo cleanup (including the
      switched-off VictoriaMetrics sync and client, once installers no longer patch them)
