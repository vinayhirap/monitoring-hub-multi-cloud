# Audit tracker

Work top to bottom. Phase order follows dependencies; priority is P1 (highest) to P3.

Statuses: Todo, In audit, Building, On dev, Done, Skipped.

## Phase A. Foundation (security and platform, everything sits on it)

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 01 | App platform: live updates, caching, DB pool, health, deploy, CI, tests, repo cleanup | P1 | Done | 2027-01-02 | 2ead6a0, 54cf1bc, 2b34d14, 0eeb16d, 1f16f71, 3f581bb, 8051cfa |
| 02 | Login, sessions, password reset, SAML SSO, CSRF, rate limit | P1 | Building | 2027-01-02 | |
| 03 | Access control: users, groups, roles, scopes, reviews | P1 | Todo | | |

## Phase B. Data coming in

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 04 | Account onboarding and credentials (AWS, Azure, GCP) | P1 | Todo | | |
| 05 | Collection pipeline: discovery, polling tiers, scheduler, retention | P1 | Todo | | |
| 06 | Host agents | P2 | Todo | | |
| 07 | On-Prem monitoring: devices, map, discovery, logs, NetFlow | P2 | Todo | | |

## Phase C. Detection

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 08 | Alert engine: evaluation, thresholds, dynamic bands, anomaly and auto-tuning | P1 | Todo | | |
| 09 | Settings (thresholds UI, metric catalog) and audit log | P1 | Todo | | |
| 10 | Maintenance windows | P2 | Todo | | |

## Phase D. Alerting and response

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 11 | Alerts page: list, counts, ack, investigation, toasts | P1 | Todo | | |
| 12 | Escalation policies and notification channels | P1 | Todo | | |
| 13 | Email Center: rules, recipients, schedules, delivery log | P2 | Todo | | |
| 14 | Incidents, correlation, RCA, LLM summaries | P2 | Todo | | |

## Phase E. Daily-use views

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 15 | Account view and service list, health score | P1 | Todo | | |
| 16 | Resource detail pages and metric charts (incl. WAF) | P1 | Todo | | |
| 17 | Overview dashboard | P1 | Todo | | |
| 18 | Resource inventory | P2 | Todo | | |
| 19 | Topology and network map | P2 | Todo | | |
| 20 | Smart Search | P3 | Todo | | |

## Phase F. Reliability and governance

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 21 | Synthetic checks and certificates | P2 | Todo | | |
| 22 | SLOs | P2 | Todo | | |
| 23 | Status page (admin and public) | P3 | Todo | | |
| 24 | Security findings | P2 | Todo | | |
| 25 | Environments, tagging, Compliance page | P2 | Todo | | |

## Phase G. Reports, cost and extras

| # | Item | Priority | Status | Chat date | Commits |
|---|---|---|---|---|---|
| 26 | Cloud cost and cost-jump alerts | P2 | Todo | | |
| 27 | Reports (PDF, exports) | P2 | Todo | | |
| 28 | Help Center | P3 | Todo | | |
| 29 | Operational Events and Deploy Risk | P3 | Todo | | |

## Notes for other items

- 25: tests/test_environment_governance_integration.py has 4 failing tests on MySQL 8 (MH_TEST_DB=1), seen before
  the item 01 heartbeat change. CI skips these database tests.
- 01 (left over, not scheduled): the external "I'm alive" ping (01-B) is not set up on prod, so nothing outside
  the server reports it if the app stops. The code is ready; it needs HEALTHCHECK_PING_URL.
- 01 (later): one deploy script with rollback; repo cleanup (including the switched-off VictoriaMetrics sync and
  client, once installers no longer patch them).
