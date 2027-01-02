# 01. App platform: work list

Rule: no change may disturb current collection, alerting or the numbers shown.
Take a before/after snapshot on prod for each step.

- [x] 0. Remove unused modules (cloudwatch.py, discovery_ec2.py, ec2_cpu_collector.py)
- [x] A. Heartbeat for every background job, shown in health detail
- [ ] B. External "I'm alive" ping, sent only while jobs are healthy
      (built: app/collector/external_ping.py, HEALTHCHECK_PING_URL; NOT set up on prod, so no ping is sent)
- [x] C. DB pool waits briefly, then returns 503
- [x] D. CI runs tests and the frontend build
- [x] E. Safe redeploy, no VictoriaMetrics check, nightly DB backup (scripts/db_backup.sh)
- [x] F. WebSocket fixes and Redis status in health (passed on prod)

Item marked Done. B's setup and the "Later" work are in the tracker under "Notes for other items".
