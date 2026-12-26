# app/collector/alert_evaluator.py
"""
Production alert evaluator.

- Reads latest metric per resource from the `metrics` table (a last-value
  cache, upserted every standard-tier cycle — see metrics_writer.py; it is
  NOT a history table, so "was this sustained" can't be answered by
  querying it for a time range).
- Joins with thresholds per service type and account.
- Requires a breach to be RE-CONFIRMED for thresholds.evaluation_period
  minutes before it becomes a visible alert (alert_pending holds the
  candidate until then) — this is the "for N minutes" semantics the column
  was added for but that the evaluator never actually read.
- Requires the same number of consecutive healthy readings before
  resolving an active alert, to stop single-good-reading flapping.
- Touches last_seen_at on every cycle a still-open alert is re-confirmed
  (breach OR pending-recovery), so the API can tell "still breaching, just
  hasn't changed" apart from "haven't heard from this metric in hours" —
  without silently resolving the latter (see 008_revert_falsely_resolved_alerts.sql
  for why that was tried before and reverted).
- Publishes new alerts AND resolutions to Redis for real-time WebSocket push.

Standard tier runs every 5 minutes (app/collector/scheduler.py), so one
"cycle" below is ~5 minutes unless that scheduler interval changes.
"""
import json
import logging
import math
from app.db import get_connection
from app import environment_classifier as _envc
from app.env_tiers import to_tier as _to_tier
from app import priority as _priority
from app.collector import env_polling as _ep
from app.ws.publisher import publish_alert, publish_alert_resolved
from app.alert_rules import (
    SYSTEM_METRICS, cadence_class_sql, eval_window_sql, hard_expiry_hours_sql,
)
from app.threshold_defaults import (
    is_placeholder_threshold, AWS_METRIC_NAME_TO_DB_NAME, normalize_service_key,
    is_capacity_percent_metric, is_static_only_metric, alert_floor,
    is_integer_metric, integerize_limit,
)

# 2026-09-15 fix: this background evaluator resolves alerts directly via SQL
# (both the stale/stopped-instance sweep in _auto_resolve_stale_alerts() and
# the normal healthy-streak recovery path below) and, until this patch,
# never told either API-layer cache that anything changed. Every alerts.py
# mutation endpoint (ack/resolve/mute/bulk-ack) already calls BOTH of these
# together -- see alerts.py's own comment above _invalidate_cache() and
# live_data.py's docstring on invalidate_accounts_cache() for the exact
# "Overview banner says 3 WARNING, Alerts page says 0 Active" symptom this
# omission produces: live_data.py's _accounts_cache (up to 60s TTL) and
# alerts.py's own _alerts_cache/_counts_cache kept serving pre-resolve
# critical/warning counts after a bulk auto-resolve, because nothing here
# ever called the one function that clears them. Importing both here mirrors
# exactly what every API-triggered resolve path already does.
from app.api.live_data import invalidate_accounts_cache
from app.api.alerts import _invalidate_cache

logger = logging.getLogger(__name__)

# Must track app/collector/scheduler.py's STANDARD_INTERVAL. Kept as a
# separate constant (not imported) so this module has no import-time
# dependency on the scheduler; if you change STANDARD_INTERVAL, update
# this too.
CYCLE_MINUTES = 5

# Evaluations also run on the 2-min critical tick for P1 metrics (scheduler.py). A
# breach/healthy counter must only advance when at least this long has passed since the
# last COUNTED cycle, so an extra evaluation is never an extra "cycle": evaluation_period
# semantics are unchanged, only the FIRST detection gets faster.
#
# THE CLOCK IS cycle_at, NOT last_seen_at (fixed 2026-09-30, migration 074). This used to
# compare against last_seen_at, which every evaluation overwrites -- including the ones that
# did not advance the counter. Anything evaluated every 2 minutes therefore never saw a gap
# of 240 s, its counter never moved, and an open P1 alert (ELB 5xx, RDS CPU...) could never
# auto-resolve. cycle_at is only moved when a cycle is actually counted (or on a breach /
# creation), so it measures what the gate is meant to measure.
#
# ORDER MATTERS: MySQL assigns SET columns left to right, so in every UPDATE the counter
# (healthy_streak / breach_cycles) must be assigned BEFORE cycle_at -- otherwise the gate
# would read the freshly-assigned cycle_at (= now) and never open.
MIN_CYCLE_SECONDS = 240
_CYCLE_DUE_SQL = (f"COALESCE(cycle_at, triggered_at) <= "
                  f"DATE_SUB(UTC_TIMESTAMP(), INTERVAL {MIN_CYCLE_SECONDS} SECOND)")
_GATED_STREAK_SQL = f"IF({_CYCLE_DUE_SQL}, healthy_streak + 1, healthy_streak)"
_GATED_CYCLE_AT_SQL = f"IF({_CYCLE_DUE_SQL}, UTC_TIMESTAMP(), cycle_at)"
# alert_pending has first_breach_at where alerts have triggered_at
_PENDING_CYCLE_DUE_SQL = (f"COALESCE(cycle_at, first_breach_at) <= "
                          f"DATE_SUB(UTC_TIMESTAMP(), INTERVAL {MIN_CYCLE_SECONDS} SECOND)")

# alerts.environment / alert_pending.environment are VARCHAR(50) after
# db/migrations/059 (were VARCHAR(10): an "Environment=development" tag
# (11 chars) raised "Data too long" on INSERT under MySQL 8 strict mode and
# aborted the WHOLE evaluation cycle for every account).
ENVIRONMENT_MAX_LEN = 50


def _environment_from_tags(raw_tags):
    """resources.tags -> "prod" | "nonprod" (the Environment tag, no tag = prod). Never raises:
    tags may be NULL, the JSON literal "null", a non-object, or hold
    non-string values -- each of which used to throw outside any try and
    abort the whole cycle."""
    try:
        tags = json.loads(raw_tags or "{}")
    except Exception:
        tags = {}
    if not isinstance(tags, dict):
        tags = {}
    env = tags.get("environment", tags.get("Environment", "prod"))
    # dev / uat / sit / test / staging / non-prod -> nonprod; production, no tag, or anything unrecognised -> prod
    return _to_tier(env)[:ENVIRONMENT_MAX_LEN]


def _classified_environment(row):
    """Environment label for one reading when ENV_AWARE_CLASSIFICATION is on (phase 4a).

    Uses the classification persisted on the resource (resources.env_resolved: manual
    override > tag > name > account default, see app/environment_classifier.py). If the
    resource has not been classified yet it is resolved here from its tags and ID, so the
    first evaluation after enabling the flag never falls back to the old "default to prod".

    Returns prod | nonprod. A resource nobody has placed yet resolves to prod (the fail-safe), and a value
    stored before the two-environment model ("uat", "dev", "unknown", "ignore") is mapped the same way, so
    nothing here can suppress an alert that production strength would raise.
    """
    env = row.get("env_resolved")
    if not env:
        env = _envc.resolve_environment(
            tags=row.get("tags"), resource_id=row.get("aws_resource_id")).env
    return _to_tier(env)[:ENVIRONMENT_MAX_LEN]


def _select_threshold_rows(rows):
    """
    One threshold per (account, resource, metric) per cycle.

    ALB and NLB are both stored as resources.resource_type='elb' and share
    catalog metric names (HealthyHostCount / UnHealthyHostCount -- both now
    matched via AWS_METRIC_NAME_TO_DB_NAME), so the evaluation join returns
    the ALB AND the NLB threshold row for every load balancer. Evaluating
    both double-counted breach_cycles (early promotion) and let one row
    clear the pending candidate the other had just touched. Keep only the
    row whose catalog service matches the resource's ARN
    (normalize_service_key), then dedupe deterministically on the lowest
    threshold id.
    """
    chosen = {}
    for row in rows:
        service = (row.get("service") or "").lower()
        if row.get("resource_type") == "elb" and service in ("alb", "nlb"):
            key_service = normalize_service_key("elb", row.get("aws_resource_id") or "")
            if key_service in ("alb", "nlb") and key_service != service:
                continue
        key = (row["aws_account_id"], row["aws_resource_id"], (row["metric_name"] or "").lower())
        prev = chosen.get(key)
        if prev is None or (row.get("threshold_id") or 0) < (prev.get("threshold_id") or 0):
            chosen[key] = row
    return list(chosen.values())


def compare(value, threshold, op):
    if threshold is None or value is None:
        return False
    try:
        v = float(value)
        t = float(threshold)
    except (TypeError, ValueError):
        return False
    ops = {
        ">":  v >  t,
        ">=": v >= t,
        "<":  v <  t,
        "<=": v <= t,
    }
    return ops.get(op, False)


# A baseline bucket needs at least this many post-clip samples (see
# app/collector/baseline.py's CLIP_SIGMA) before it's trusted at FULL
# weight against the static threshold. Below this, the dynamic band is
# blended with the static threshold in proportion to how much history
# the bucket actually has -- see the "CONFIDENCE" blending below. This
# smooths the cold-start transition: a bucket that just crossed
# baseline.py's MIN_SAMPLES_PER_BUCKET (3) used to jump straight from
# "100% static" to "100% dynamic" in one nightly recompute, which could
# visibly move an alert's effective threshold in a single step. Blending
# means that jump is gradual across the next several weeks of history
# instead of a one-time cliff.
CONFIDENT_SAMPLES = 20


def _baseline_bucket(cursor, aws_account_id, aws_resource_id, metric_name):
    """(mean, stddev, sample_count) for this resource+metric's CURRENT
    hour-of-day/day-of-week bucket, or None. Account-scoped (see migration
    046). HOUR()/WEEKDAY() are evaluated in UTC (UTC_TIMESTAMP) because
    baseline.py buckets CloudWatch datapoint timestamps, which are UTC; using
    NOW() here would silently look up the wrong slot on any DB whose session
    time zone is not UTC."""
    cursor.execute("""
        SELECT mean_value, stddev_value, sample_count
        FROM metric_baseline
        WHERE aws_account_id = %s AND resource_id = %s AND metric_name = %s
          AND hour_of_day = HOUR(UTC_TIMESTAMP()) AND day_of_week = WEEKDAY(UTC_TIMESTAMP())
    """, (aws_account_id, aws_resource_id, metric_name))
    row = cursor.fetchone()
    if not row:
        return None
    return (row["mean_value"], row["stddev_value"] or 0, row.get("sample_count") or 0)


def _dynamic_bounds(cursor, aws_account_id, aws_resource_id, metric_name, comparison, k,
                     static_warning=None, static_critical=None, bucket=None):
    """
    Looks up this resource+metric's current hour-of-day/day-of-week
    bucket in metric_baseline (populated by app/collector/baseline.py) and
    returns (warning, critical), or None if there is no usable bucket
    (cold start, or a flat-line metric with stddev 0 -- any deviation from a
    flat line would "breach", which is noise, not signal).

    dynamic critical = mean +/- k * stddev (">"/">=" metrics are bad when
    HIGH -> mean + k*stddev; "<"/"<=" metrics are bad when LOW -> mean -
    k*stddev). warning uses a tighter 0.66*k band.

    CONFIDENCE BLENDING: below CONFIDENT_SAMPLES the band is blended toward
    the static threshold by sample_count / CONFIDENT_SAMPLES, so a bucket
    that just crossed baseline.py's MIN_SAMPLES_PER_BUCKET does not jump from
    100% static to 100% dynamic in one step.

    NOTE: this returns the RAW band. Guard rails (clamp_dynamic_bounds) are
    applied by the caller so this function keeps its historical contract.
    """
    # `bucket` lets a caller that already holds the (mean, stddev, samples) for this hour/weekday supply it, so the Settings
    # page can compute the limits in force for a whole account from ONE batched query with exactly this arithmetic
    # (app/threshold_effective.py) instead of keeping a second copy of the formula that could drift.
    if bucket is None:
        bucket = _baseline_bucket(cursor, aws_account_id, aws_resource_id, metric_name)
    if not bucket:
        return None
    mean, stddev, sample_count = bucket
    if stddev == 0:
        return None

    warn_k = k * 0.66
    if comparison in (">", ">="):
        dyn_warning, dyn_critical = mean + warn_k * stddev, mean + k * stddev
    else:  # "<", "<="
        dyn_warning, dyn_critical = mean - warn_k * stddev, mean - k * stddev

    if (static_warning is None or static_critical is None
            or sample_count >= CONFIDENT_SAMPLES):
        return (dyn_warning, dyn_critical)

    weight = max(0.0, min(1.0, sample_count / CONFIDENT_SAMPLES))
    return (weight * dyn_warning + (1 - weight) * float(static_warning),
            weight * dyn_critical + (1 - weight) * float(static_critical))


# GUARD RAILS for dynamic thresholds (2026-09-20 audit) --------------------
# mean +/- k*stddev is only meaningful relative to a metric's real-world
# limits, and it had none:
#   * a quiet resource (CPU 2% +/- 0.5) got a CRITICAL line at ~3.5%;
#   * a noisy percentage metric got a line above 100% and could never fire;
#   * auto_tune_static_thresholds() flips rows to dynamic automatically, so
#     a human never reviewed the resulting band.
# A dynamic band may therefore RELAX a static threshold by any amount (that is
# its whole purpose: stop chronic noise) but may TIGHTEN it by at most
# MAX_TIGHTEN_FACTOR, and percentage bands are capped just under 100.
MAX_TIGHTEN_FACTOR = 0.5   # ">" band may not fall below 50% of the static value
PERCENT_CAP = 99.9


def clamp_dynamic_bounds(dyn_warning, dyn_critical, static_warning, static_critical,
                          comparison, unit=None):
    """Guard-railed dynamic band -> (warning, critical).

    * WARNING may tighten to at most MAX_TIGHTEN_FACTOR of the static value
      (an "unusual for this resource" early signal) and relax without limit.
    * CRITICAL may only RELAX, never tighten: it is never lower than the static
      critical (never higher, for "<"). A statistically unusual reading that
      has not reached the configured critical line is a WARNING, not an
      outage. (Observed in prod on the first day: an EC2 memory alert went
      CRITICAL at 81.2% against a dynamic band of 81.03%, while the static
      critical was well above that.)
    * Percentage bands are capped at 99.9 so they can never become unreachable.
    """
    sw, sc = float(static_warning), float(static_critical)
    if comparison in (">", ">="):
        floor_w = sw * MAX_TIGHTEN_FACTOR
        w = max(dyn_warning, floor_w)
        c = max(dyn_critical, sc)
        if (unit or "").lower() == "percent" and sc <= 100:
            cap = PERCENT_CAP if sc <= PERCENT_CAP else sc
            w, c = min(w, cap), min(c, cap)
        if w > c:
            w = c
    else:
        # lower-is-worse: "tightening" means a HIGHER trip point
        ceil_w = sw / MAX_TIGHTEN_FACTOR if sw > 0 else sw
        w = min(dyn_warning, ceil_w)
        c = min(dyn_critical, sc)
        if c > w:
            c = w
    return w, c


# ANOMALY-ONLY mode (placeholder thresholds): see threshold_defaults.py
ANOMALY_MIN_RATIO = 1.5      # must also exceed 1.5x the bucket mean
ANOMALY_MIN_CYCLES = 3       # ~15 min sustained on the 5-min tier


def _anomaly_only_bound(cursor, aws_account_id, aws_resource_id, metric_name, k, bucket=None):
    """Upper anomaly line for a volume metric, or None when there is not
    enough evidence to alert at all (cold start / low confidence / flat)."""
    if bucket is None:
        bucket = _baseline_bucket(cursor, aws_account_id, aws_resource_id, metric_name)
    if not bucket:
        return None
    mean, stddev, n = bucket
    if n < CONFIDENT_SAMPLES or stddev == 0:
        return None
    line = mean + max(k, 3.0) * stddev
    if mean > 0:
        line = max(line, mean * ANOMALY_MIN_RATIO)
    # absolute size floor (threshold_defaults.ALERT_MIN_ABSOLUTE): an idle resource's tiny baseline must not
    # turn a trivial reading into an alert
    return max(line, alert_floor(metric_name))


def _required_cycles(evaluation_period_minutes):
    """
    thresholds.evaluation_period is in minutes (default 5 -- i.e. one
    cycle, which reproduces the old fire-immediately behavior for anyone
    who hasn't deliberately raised it). Round UP so a period of e.g. 12
    minutes still requires 3 full cycles, not 2 (never resolve/fire on
    LESS confirmation than configured).
    """
    period = evaluation_period_minutes or CYCLE_MINUTES
    return max(1, math.ceil(period / CYCLE_MINUTES))


OPEN_STATUSES = ("active", "acknowledged")

# An alert whose evaluation input has vanished (threshold disabled, metric
# de-selected) is only resolved once the evaluator has NOT confirmed it for
# this long -- protects against a Settings edit that briefly removes and
# re-adds a threshold row.
ORPHAN_GRACE_MINUTES = 30
RESOURCE_GONE_HOURS = 24
PENDING_EXPIRY_MINUTES = 30


# REQUEST-DRIVEN METRICS THAT GO SILENT WHEN THERE IS NOTHING TO MEASURE (2026-09-30).
# CloudWatch publishes ELB TargetResponseTime only for periods in which the load balancer handled requests,
# so an idle load balancer stops producing readings and its alert sits in `stale` ("NO DATA") for the full
# 72 h hard expiry although nothing is wrong that anyone could observe. If the paired traffic metric was
# OBSERVED at zero for the whole window, the silence means "no traffic": close the alert as `no_traffic`
# (auditable, and it re-opens by itself if the metric breaches again). If the traffic metric is missing or
# non-zero the rule does nothing and the normal stale / 72 h behaviour applies.
# (resource_type, stored metric name) -> stored name of the traffic metric
NO_DATA_MEANS_IDLE = {("elb", "responselatency"): "requestcount"}
IDLE_RESOLVE_MINUTES = 60


def _resolve_ids(cursor, ids, reason):
    """Resolve alerts by id, recording WHY. Returns rows changed. Only ever
    touches still-open rows so a concurrent human action is never overwritten."""
    ids = list(ids)
    total = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        fmt = ",".join(["%s"] * len(chunk))
        cursor.execute(f"""
            UPDATE alerts
            SET status = 'resolved', resolved_at = UTC_TIMESTAMP(),
                last_seen_at = UTC_TIMESTAMP(),
                resolution_reason = %s, resolved_by = 'system'
            WHERE id IN ({fmt}) AND status IN ('active', 'acknowledged')
        """, (reason, *chunk))
        total += cursor.rowcount
    return total


def _auto_resolve_stale_alerts(cursor):
    """
    Auto-resolves an open (active OR acknowledged) alert ONLY when the thing
    it describes definitively no longer exists / can no longer be true.
    Every resolution records `resolution_reason` so it is auditable and
    distinguishable from a human click. Never "silence == healthy" (see
    db/migrations/008_revert_falsely_resolved_alerts.sql).

      account_inactive    the account was removed/deactivated
      resource_gone       no `resources` row at all, OR (AWS) discovery has
                          not seen the resource for RESOURCE_GONE_HOURS
      instance_stopped    EC2 in a definitive stopped/terminated state
                          (now ACCOUNT-scoped; it used to match any account's
                          same-id instance)
      threshold_disabled  no enabled threshold governs this metric any more
                          (disabled/deleted/de-selected) and the evaluator has
                          not confirmed the alert for ORPHAN_GRACE_MINUTES
      no_traffic          a request-driven metric (ELB TargetResponseTime) went silent because
                          its paired traffic metric was observed at zero for IDLE_RESOLVE_MINUTES
      no_data_expired     stale (no reading) for the cadence-class hard expiry
                          (72h core/extended, 7d slow tier) -- not a live
                          signal any more, and it re-opens on its own if the
                          metric breaches again

    Returns (total, {reason: count}).
    """
    by_reason = {}

    def run(reason, sql, params=()):
        cursor.execute(sql, params)
        ids = [row["id"] for row in cursor.fetchall()]
        if ids:
            n = _resolve_ids(cursor, ids, reason)
            if n:
                by_reason[reason] = by_reason.get(reason, 0) + n

    open_in = "('active','acknowledged')"

    # account removed / deactivated
    run("account_inactive", f"""
        SELECT a.id FROM alerts a
        JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
        LEFT JOIN aws_accounts aa ON aa.id = r.aws_account_id AND aa.status = 'active'
        WHERE a.status IN {open_in} AND aa.id IS NULL
    """)

    # resource row is gone entirely (scoped to the alert's OWN account)
    run("resource_gone", f"""
        SELECT a.id FROM alerts a
        LEFT JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
        WHERE a.status IN {open_in} AND a.aws_account_id IS NOT NULL AND r.id IS NULL
    """)

    # AWS resource no longer reported by discovery for a long time
    run("resource_gone", f"""
        SELECT a.id FROM alerts a
        JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
        JOIN aws_accounts aa ON aa.id = a.aws_account_id AND aa.provider = 'aws'
        WHERE a.status IN {open_in}
          AND r.last_seen_at IS NOT NULL
          AND r.last_seen_at < DATE_SUB(NOW(), INTERVAL {RESOURCE_GONE_HOURS} HOUR)
    """)

    # EC2 definitively stopped/terminated -- ACCOUNT-scoped
    run("instance_stopped", f"""
        SELECT a.id FROM alerts a
        JOIN resources r ON r.resource_id = a.resource_id
                        AND r.aws_account_id = a.aws_account_id
                        AND r.resource_type = 'ec2'
                        AND r.instance_state IN ('stopped', 'terminated')
        WHERE a.status IN {open_in}
    """)

    # no enabled threshold governs this metric any more
    sys_in = ",".join(f"'{m}'" for m in SYSTEM_METRICS)
    run("threshold_disabled", f"""
        SELECT a.id FROM alerts a
        JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
        WHERE a.status IN {open_in}
          AND a.metric_name NOT IN ({sys_in})
          AND COALESCE(a.last_seen_at, a.triggered_at) < DATE_SUB(UTC_TIMESTAMP(), INTERVAL {ORPHAN_GRACE_MINUTES} MINUTE)
          AND NOT EXISTS (
              SELECT 1 FROM thresholds t
              JOIN metric_catalog mc ON mc.id = t.metric_id
              WHERE t.aws_account_id = a.aws_account_id
                AND t.resource_type  = r.resource_type
                AND t.enabled = 1
                AND {_db_metric_name_sql('r.resource_type', 'mc.metric_name')} = a.metric_name
          )
    """)

    # stale beyond the hard expiry
    run("no_data_expired", f"""
        SELECT a.id FROM alerts a
        JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
        JOIN aws_accounts aa ON aa.id = a.aws_account_id
        WHERE a.status IN {open_in}
          AND COALESCE(a.last_seen_at, a.triggered_at)
              < DATE_SUB(UTC_TIMESTAMP(), INTERVAL {hard_expiry_hours_sql('r', 'aa')} HOUR)
    """)

    # idle request-driven metric: silence with the traffic metric observed at zero == nothing to measure
    for (rtype, metric), traffic in NO_DATA_MEANS_IDLE.items():
        try:
            run("no_traffic", f"""
              SELECT a.id FROM alerts a
              JOIN resources r ON r.resource_id = a.resource_id AND r.aws_account_id = a.aws_account_id
              WHERE a.status IN {open_in}
                AND r.resource_type = %s AND LOWER(a.metric_name) = %s
                AND COALESCE(a.last_seen_at, a.triggered_at)
                      < DATE_SUB(UTC_TIMESTAMP(), INTERVAL {IDLE_RESOLVE_MINUTES} MINUTE)
                AND EXISTS (SELECT 1 FROM metric_history h
                            WHERE h.resource_id = r.id AND LOWER(h.metric_name) = %s
                              AND h.metric_timestamp >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL {IDLE_RESOLVE_MINUTES} MINUTE))
                AND NOT EXISTS (SELECT 1 FROM metric_history h
                                WHERE h.resource_id = r.id AND LOWER(h.metric_name) = %s
                                  AND h.metric_timestamp >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL {IDLE_RESOLVE_MINUTES} MINUTE)
                                  AND h.metric_value > 0)
            """, (rtype, metric, traffic, traffic))
        except Exception:
            # this rule must never take the rest of the sweep (or the evaluation cycle) down with it;
            # the normal stale / 72 h expiry still applies
            logger.exception("no_traffic sweep failed (non-fatal)")

    # unattributable legacy rows (aws_account_id NULL) can never appear in any
    # view; let them expire instead of lingering as ghosts
    run("no_data_expired", f"""
        SELECT a.id FROM alerts a
        WHERE a.status IN {open_in} AND a.aws_account_id IS NULL
          AND COALESCE(a.last_seen_at, a.triggered_at) < DATE_SUB(UTC_TIMESTAMP(), INTERVAL 72 HOUR)
    """)

    # pending breach candidates that were never re-confirmed must not be
    # able to combine with a LATER, unrelated blip into a "sustained" breach
    cursor.execute(
        "DELETE FROM alert_pending WHERE last_seen_at < DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s MINUTE)",
        (PENDING_EXPIRY_MINUTES,),
    )

    total = sum(by_reason.values())
    return total, by_reason


def _touch_pending(cursor, aws_account_id, resource_id, metric_name, severity, environment,
                    metric_value, threshold_value):
    """Upsert a breach candidate; returns the row's state AFTER the touch.
    aws_account_id is REQUIRED (see migration 046)."""
    cursor.execute(f"""
        INSERT INTO alert_pending
            (aws_account_id, resource_id, metric_name, severity, environment,
             first_breach_at, last_seen_at, breach_cycles, cycle_at,
             current_value, threshold_value)
        VALUES (%s, %s, %s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP(), 1, UTC_TIMESTAMP(), %s, %s)
        ON DUPLICATE KEY UPDATE
            breach_cycles   = IF({_PENDING_CYCLE_DUE_SQL}, breach_cycles + 1, breach_cycles),
            cycle_at        = IF({_PENDING_CYCLE_DUE_SQL}, UTC_TIMESTAMP(), cycle_at),
            last_seen_at    = UTC_TIMESTAMP(),
            current_value   = VALUES(current_value),
            threshold_value = VALUES(threshold_value),
            severity = IF(VALUES(severity) = 'CRITICAL', 'CRITICAL', severity)
    """, (aws_account_id, resource_id, metric_name, severity, environment,
          metric_value, threshold_value))

    cursor.execute("""
        SELECT breach_cycles, severity, first_breach_at
        FROM alert_pending
        WHERE aws_account_id = %s AND resource_id = %s AND metric_name = %s
    """, (aws_account_id, resource_id, metric_name))
    return cursor.fetchone()


def _clear_pending(cursor, aws_account_id, resource_id, metric_name):
    cursor.execute("""
        DELETE FROM alert_pending
        WHERE aws_account_id = %s AND resource_id = %s AND metric_name = %s
    """, (aws_account_id, resource_id, metric_name))


def evaluate_alerts(p1_only=False):
    """p1_only=True: evaluate only polling_model.p1_metric_keys() (called on
    every 2-min critical tick) and skip the stale-alert sweep, which the
    full 5-min evaluation already runs."""
    conn   = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        _evaluate_alerts_body(conn, cursor, p1_only=p1_only)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cursor.close()
        conn.close()


def _silenced_now(cursor):
    """{(account_id, resource_id): reason} for active maintenance windows.
    Never lets a maintenance-lookup failure stop alert evaluation."""
    try:
        from app.collector.maintenance import active_silenced_map
        return active_silenced_map(cursor)
    except Exception as e:
        logger.warning(f"maintenance lookup failed (alerts evaluated un-silenced): {e}")
        return {}


def _db_metric_name_sql(resource_type_col="r.resource_type", catalog_col="mc.metric_name"):
    """
    SQL expression equivalent to threshold_defaults.resolve_db_metric_name():
    "given a metric_catalog row's metric_name and resource_type, what string
    actually appears in metrics.metric_name?" -- built from the SAME
    AWS_METRIC_NAME_TO_DB_NAME table `resolve_db_metric_name()` uses, so the
    two can never drift apart again.

    2026-09-21: this evaluator's JOIN used to be a plain
    "mc.metric_name = m.metric_name". metric_catalog stores the OFFICIAL
    CloudWatch name (e.g. "HTTPCode_Target_5XX_Count"); the collector writes
    readings under a hand-picked abbreviation for a handful of AWS metrics
    (e.g. "errors5xx") -- see threshold_defaults.py's own comment on
    AWS_METRIC_NAME_TO_DB_NAME. A literal string match therefore NEVER
    matched for these, so no threshold was ever looked up for them: RDS
    DatabaseConnections/FreeStorageSpace and ELB
    HTTPCode_Target_5XX_Count/TargetResponseTime could never alert, on any
    account, since this evaluator was written -- found auditing the Services
    page's ELB tile, not introduced by this audit's other changes.
    """
    case = "CASE "
    for (rtype, cw_name), db_name in AWS_METRIC_NAME_TO_DB_NAME.items():
        case += (f"WHEN {resource_type_col} = '{rtype}' AND {catalog_col} = '{cw_name}' "
                 f"THEN '{db_name}' ")
    case += f"ELSE LOWER({catalog_col}) END"
    return case


def _env_poll_row_info(row, p1_keys=None):
    """(evaluate, alert_for_scale) for one reading under ENV_POLLING_ENABLED (Phase 4c).

    evaluate  False only for a NON-PROD non-critical AWS metric while POLL_NONPROD_EVAL_CRITICAL_ONLY is
              on (Vinay's design: NON-PROD evaluates critical-class metrics only).
    scale     factor on the required breach / healthy cycles for a metric the collector
              polls less often, so N cycles still means N independent readings (and a NON-PROD
              alert needs a longer breach before it opens). 1 for everything on prod cadence.

    Flag off, a non-AWS provider, a prod-like or unknown environment -> (True, 1)."""
    if not _ep.enabled() or (row.get("provider") or "aws") != "aws":
        return True, 1
    from app.collector import polling_model as _pm
    rtype, metric = row.get("resource_type"), (row.get("metric_name") or "").lower()
    env = row.get("env_resolved")
    critical = _ep.is_critical_metric(rtype, metric, p1_keys)
    base = _pm.base_interval_seconds("aws", rtype, metric)
    evaluate = _ep.evaluate_for_alerts(env, critical, rtype, base_interval=base)
    if base is None:                 # Describe-API metric: never slowed
        return evaluate, 1
    return evaluate, _ep.alert_for_scale(env, base, critical, rtype)


def _evaluate_alerts_body(conn, cursor, p1_only=False):
    """
    Body of evaluate_alerts(), split out so the connection/cursor acquired in
    evaluate_alerts() are released via try/finally even if a MySQL deadlock
    (observed in production, Sep 5 2026) or any other exception happens
    partway through.
    """
    stale_total, stale_by_reason = (0, {}) if p1_only else _auto_resolve_stale_alerts(cursor)
    conn.commit()
    if stale_total:
        logger.info(f"Auto-resolved {stale_total} alert(s): "
                    + ", ".join(f"{n} {r}" for r, n in sorted(stale_by_reason.items())))
        invalidate_accounts_cache()
        _invalidate_cache()
        try:
            publish_alert_resolved(alert_id=None, account_id=None, bulk=True)
        except Exception as e:
            logger.warning(f"Bulk-resolve publish failed: {e}")

    silenced_map = _silenced_now(cursor)

    # Phase 4a: only when the flag is on do we read the classification columns (migration 083),
    # so a deploy that races the migration -- or a box that never enables the flag -- runs the
    # exact query it always did.
    env_cols = ", r.env_resolved, r.env_source" if _envc.flag_enabled() else ""
    # Phase 4c: the provider is only needed to keep env-aware polling AWS-only.
    if _ep.enabled():
        env_cols += ", aa.provider AS provider"

    # ── Latest metric per resource+metric ─────────────────────
    # `metrics` is a last-value cache with UNIQUE (resource_id, metric_name)
    # (migration 004), so no "latest per pair" self-join is needed.
    # The freshness window is per COLLECTION CADENCE (alert_rules.py): the
    # old flat 10 minutes could never see hourly/daily extended-tier metrics.
    cursor.execute(f"""
        SELECT
            m.resource_id          AS db_resource_id,
            r.resource_id          AS aws_resource_id,
            r.resource_type,
            r.aws_account_id,
            r.tags{env_cols},
            r.region,
            aa.account_name,
            aa.default_region,
            {cadence_class_sql('r', 'aa', 'm.metric_name')} AS cadence,
            mc.unit                AS unit,
            mc.service             AS service,
            m.metric_name,
            m.metric_value,
            m.metric_timestamp,
            t.id                   AS threshold_id,
            t.warning_value,
            t.critical_value,
            t.comparison,
            t.evaluation_period,
            t.use_dynamic,
            t.dynamic_k
        FROM metrics m
        JOIN resources r
            ON r.id = m.resource_id
        JOIN aws_accounts aa
            ON aa.id = r.aws_account_id
           AND aa.status = 'active'
        JOIN metric_catalog mc
            ON {_db_metric_name_sql('r.resource_type', 'mc.metric_name')} = m.metric_name
        JOIN thresholds t
            ON t.metric_id       = mc.id
           AND t.resource_type   = r.resource_type
           AND t.aws_account_id  = r.aws_account_id
           AND t.enabled         = 1
        WHERE m.metric_timestamp >= DATE_SUB(UTC_TIMESTAMP(), INTERVAL {eval_window_sql('r', 'aa', 'm.metric_name')} MINUTE)
        ORDER BY t.id
    """)

    rows = _select_threshold_rows(cursor.fetchall())
    if _ep.enabled():
        # Phase 4c: NON-PROD evaluates critical-class metrics only (POLL_NONPROD_EVAL_CRITICAL_ONLY).
        from app.collector.polling_model import p1_metric_keys as _p1k
        _keys = _p1k()
        rows = [r for r in rows if _env_poll_row_info(r, _keys)[0]]
    if p1_only:
        from app.collector.polling_model import p1_metric_keys
        p1 = p1_metric_keys()
        rows = [r for r in rows
                if (r["resource_type"], (r["metric_name"] or "").lower()) in p1
                # on-prem devices / checks report every minute (port series have per-port names)
                or r["resource_type"] in ("netdevice", "netcheck")]
    # Release the read snapshot before per-row writes start.
    conn.commit()
    logger.info(f"Evaluating {len(rows)} metric readings")

    stats = {"new": 0, "resolved": 0, "already_open": 0,
             "pending_touched": 0, "reopened": 0, "failed": 0}

    for row in rows:
        # Per-row isolation (audit B07): each reading is its own short
        # transaction. Previously ONE exception (deadlock, "Data too long",
        # bad tag JSON) rolled back the whole cycle for EVERY account, every
        # 5 minutes, until the offending row went away. Redis pushes are
        # deferred until after the row commits so clients are never told
        # about an alert that was rolled back.
        try:
            publishes = _evaluate_row(cursor, row, silenced_map, stats)
            conn.commit()
        except Exception as e:
            stats["failed"] += 1
            try:
                conn.rollback()
            except Exception:
                pass
            logger.error(
                f"Alert evaluation failed for account={row.get('aws_account_id')} "
                f"resource={row.get('aws_resource_id')} metric={row.get('metric_name')}: {e}"
            )
            continue
        for fn in publishes:
            try:
                fn()
            except Exception as e:
                logger.warning(f"Alert publish failed: {e}")

    # New alerts must invalidate too (2026-09-29): previously only resolves did,
    # so a NEW alert reached the Alerts page but the Overview kept serving its
    # cached snapshot. (The alert readers are also fingerprint-validated now, so
    # this is belt and braces for this worker's own caches.)
    if stats["new"] or stats["resolved"] or stats["reopened"]:
        invalidate_accounts_cache()
        _invalidate_cache()

    # Phase 4b: priority P1-P4 for every open alert (PRIORITY_ENABLED, default off). One set-based pass, so
    # it also covers alerts raised by synthetic checks and anomaly detection, and a reclassified resource
    # moves its open alerts. It never touches severity, status or notifications, and a failure here is
    # logged and skipped.
    if _priority.enabled():
        try:
            pr = _priority.refresh_open_alert_priorities(cursor, use_resolved_env=_envc.flag_enabled())
            conn.commit()
            if pr["changed"]:
                logger.info(f"Alert priority updated on {pr['changed']} of {pr['checked']} open alert(s)")
                invalidate_accounts_cache()
                _invalidate_cache()
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            logger.warning(f"Alert priority refresh failed: {e}")

    logger.info(
        f"Alert evaluation complete — "
        f"new: {stats['new']}, resolved: {stats['resolved']}, already open: {stats['already_open']}, "
        f"reopened after escalation: {stats['reopened']}, pending touched: {stats['pending_touched']}, "
        f"failed rows: {stats['failed']}"
    )


def _evaluate_row(cursor, row, silenced_map, stats):
    """
    Evaluate one (resource, metric, threshold) reading. Writes through
    `cursor` (the caller commits / rolls back) and returns zero-arg
    callables that publish to Redis -- run by the caller only AFTER the
    commit succeeded.
    """
    publishes = []
    aws_resource_id = row["aws_resource_id"]
    metric_name     = row["metric_name"]
    metric_value    = row["metric_value"]
    aws_account_id  = row["aws_account_id"]
    cadence         = row["cadence"]
    # Hourly/daily metrics are one reading per collection; requiring N
    # 5-minute "cycles" of the SAME reading would be meaningless.
    required_cycles = _required_cycles(row["evaluation_period"]) if cadence == "core" else 1

    env_aware = _envc.flag_enabled()
    environment = (_classified_environment(row) if env_aware
                   else _environment_from_tags(row.get("tags")))

    warning_value, critical_value = row["warning_value"], row["critical_value"]
    comparison = row["comparison"]
    anomaly_only = is_placeholder_threshold(warning_value, critical_value, comparison)
    severity_cap = None

    if anomaly_only:
        # Placeholder default (see threshold_defaults.PLACEHOLDER_THRESHOLD):
        # volume is not failure. Alert only on a sustained, confident,
        # statistically extreme reading vs. this resource's OWN baseline,
        # never above WARNING.
        line = _anomaly_only_bound(cursor, aws_account_id, aws_resource_id,
                                   metric_name, row["dynamic_k"] or 3.0)
        required_cycles = max(required_cycles, ANOMALY_MIN_CYCLES) if cadence == "core" else 1
        severity_cap = "WARNING"
        if line is None:
            warning_value = critical_value = None
        else:
            warning_value = critical_value = line
    elif row.get("use_dynamic") and not is_static_only_metric(metric_name):
        # Capacity-percent metrics (disk/mem used %) and availability /
        # absolute-limit metrics (healthy hosts, status checks, cert expiry,
        # failed jobs ...) are always evaluated against the static line even
        # if use_dynamic=1 was set (by the tuner earlier, or by hand): see
        # threshold_defaults.is_static_only_metric.
        dynamic = _dynamic_bounds(
            cursor, aws_account_id, aws_resource_id, metric_name,
            comparison, row["dynamic_k"] or 3.0,
            static_warning=warning_value, static_critical=critical_value,
        )
        if dynamic is not None:
            warning_value, critical_value = clamp_dynamic_bounds(
                dynamic[0], dynamic[1], row["warning_value"], row["critical_value"],
                comparison, row.get("unit"))

    # Count metrics: a learned (dynamic / anomaly) line is shown and recorded as a whole number. Behaviour for whole-number
    # readings is identical (threshold_defaults.integerize_limit); typed limits are never altered.
    if (anomaly_only or (row.get("use_dynamic") and not is_static_only_metric(metric_name))) \
            and is_integer_metric(row.get("unit"), metric_name):
        warning_value = integerize_limit(warning_value, comparison)
        critical_value = integerize_limit(critical_value, comparison)

    # Phase 4c: a metric the collector polls less often (NON-PROD, ENV_POLLING_ENABLED) needs
    # proportionally more cycles -- N cycles must still mean N independent readings. Applied once,
    # after the anomaly floor above. Prod cadence, extended/slow cadence and flag-off: unchanged.
    if cadence == "core" and _ep.enabled():
        poll_scale = _env_poll_row_info(row)[1]
        if poll_scale > 1:
            required_cycles *= poll_scale

    is_critical = compare(metric_value, critical_value, comparison) and severity_cap is None
    is_warning  = compare(metric_value, warning_value,  comparison)

    # SIZE FLOOR (threshold_defaults.ALERT_MIN_ABSOLUTE), every mode: a reading at or below the floor is never a
    # breach, whatever the configured / adaptive / anomaly line says. Severity still follows the configured lines;
    # the threshold recorded on the alert is lifted to the floor so "12 / 1" cannot show for a floor of 10.
    floor = alert_floor(metric_name)
    if floor and comparison in (">", ">=") and metric_value is not None:
        try:
            if float(metric_value) <= floor:
                is_critical = is_warning = False
        except (TypeError, ValueError):
            pass
        if warning_value is not None:
            warning_value = max(float(warning_value), floor)
        if critical_value is not None:
            critical_value = max(float(critical_value), floor)

    is_breaching = is_critical or is_warning

    cursor.execute("""
        SELECT id, severity, status FROM alerts
        WHERE aws_account_id = %s AND resource_id = %s AND metric_name = %s
          AND status IN ('active', 'acknowledged')
        ORDER BY id DESC LIMIT 1
    """, (aws_account_id, aws_resource_id, metric_name))
    existing = cursor.fetchone()

    if not is_breaching:
        _clear_pending(cursor, aws_account_id, aws_resource_id, metric_name)

        if existing:
            # threshold shown on the alert tracks the value actually in
            # force (static or dynamic/anomaly), matched to its severity.
            # In anomaly-only mode with no usable baseline there is no
            # line; keep the previous displayed threshold.
            resolve_threshold_value = (
                critical_value if existing["severity"] == "CRITICAL" else warning_value
            )
            if resolve_threshold_value is None:
                cursor.execute(f"""
                    UPDATE alerts SET current_value = %s,
                                      healthy_streak = {_GATED_STREAK_SQL},
                                      cycle_at = {_GATED_CYCLE_AT_SQL},
                                      last_seen_at = UTC_TIMESTAMP()
                    WHERE id = %s
                """, (metric_value, existing["id"]))
            else:
                cursor.execute(f"""
                    UPDATE alerts
                    SET current_value  = %s,
                        threshold      = %s,
                        healthy_streak = {_GATED_STREAK_SQL},
                        cycle_at       = {_GATED_CYCLE_AT_SQL},
                        last_seen_at   = UTC_TIMESTAMP()
                    WHERE id = %s
                """, (metric_value, resolve_threshold_value, existing["id"]))

            cursor.execute("SELECT healthy_streak FROM alerts WHERE id = %s", (existing["id"],))
            streak = cursor.fetchone()["healthy_streak"]

            # `existing` may be ACKNOWLEDGED: those used to be skipped by
            # the evaluator entirely, so they never resolved on recovery.
            if streak >= required_cycles:
                cursor.execute("""
                    UPDATE alerts
                    SET status = 'resolved', resolved_at = UTC_TIMESTAMP(),
                        resolution_reason = %s, resolved_by = 'system'
                    WHERE id = %s AND status IN ('active', 'acknowledged')
                """, ("placeholder_threshold" if anomaly_only and warning_value is None else "recovered",
                      existing["id"]))
                stats["resolved"] += cursor.rowcount
                if cursor.rowcount:
                    alert_id = existing["id"]
                    publishes.append(
                        lambda: publish_alert_resolved(alert_id=alert_id, account_id=aws_account_id))
        return publishes

    # ── Breaching ───────────────────────────────────────────
    if is_critical:
        severity = "CRITICAL"
    elif env_aware:
        # PROD (and anything unplaced) -> WARNING; NON-PROD -> INFO. Unplaced is never weaker than PROD.
        severity = _envc.severity_for(environment, False)
    elif _to_tier(environment) == "prod":
        severity = "WARNING"
    else:
        severity = "INFO"

    threshold_value = critical_value if is_critical else warning_value

    if existing:
        # breach_value/breach_threshold (migration 077): the reading that
        # actually breached this cycle and the line it breached. Unlike
        # current_value/threshold they are never touched on a healthy
        # cycle, so the pair always agrees with the alert's severity.
        update_fields = ["current_value = %s", "threshold = %s",
                          "breach_value = %s", "breach_threshold = %s",
                          "last_seen_at = UTC_TIMESTAMP()", "healthy_streak = 0",
                          "cycle_at = UTC_TIMESTAMP()"]
        params = [metric_value, threshold_value, metric_value, threshold_value]
        if existing["severity"] == "CRITICAL" and severity != "CRITICAL":
            # DE-ESCALATION (2026-09-21). An open CRITICAL whose reading no
            # longer reaches the critical line -- volume anomalies (never
            # CRITICAL), or an alert raised by the old evaluator against a
            # tight dynamic band -- is brought down to what it is now
            # instead of staying CRITICAL until it fully recovers.
            update_fields.append("severity = %s")
            params.append(severity)
            logger.debug(f"De-escalated alert {existing['id']} to {severity}")
        elif existing["severity"] != severity and severity == "CRITICAL":
            update_fields.append("severity = %s")
            params.append(severity)
            if existing["status"] == "acknowledged":
                # It got WORSE after a human acknowledged the milder
                # state: the acknowledgement no longer covers it.
                update_fields += ["status = 'active'", "acked = 0",
                                  "acked_by = NULL", "acked_at = NULL"]
                stats["reopened"] += 1
            logger.debug(f"Escalated alert {existing['id']} to CRITICAL")
        params.append(existing["id"])
        cursor.execute(f"UPDATE alerts SET {', '.join(update_fields)} WHERE id = %s", params)
        stats["already_open"] += 1
        return publishes

    pending = _touch_pending(
        cursor, aws_account_id, aws_resource_id, metric_name, severity, environment,
        metric_value, threshold_value,
    )
    stats["pending_touched"] += 1

    if pending["breach_cycles"] < required_cycles:
        return publishes

    promoted_severity = pending["severity"]
    if severity_cap == "WARNING" and promoted_severity == "CRITICAL":
        promoted_severity = "WARNING"
    # The pending row can hold CRITICAL from an earlier cycle while this cycle
    # only crossed warning -- store the line matching the severity raised.
    if promoted_severity == "CRITICAL" and not is_critical and critical_value is not None:
        threshold_value = critical_value
    group_key = f"{aws_account_id}:{row['resource_type']}:{metric_name}"
    silence_reason = silenced_map.get((aws_account_id, aws_resource_id))
    cursor.execute("""
        INSERT INTO alerts
            (aws_account_id, resource_id, metric_name, severity,
             environment, group_key, status, triggered_at, last_seen_at, cycle_at,
             healthy_streak, current_value, threshold, breach_value, breach_threshold,
             silenced, silenced_reason)
        VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, UTC_TIMESTAMP(), UTC_TIMESTAMP(), 0, %s, %s, %s, %s, %s, %s)
    """, (
        aws_account_id, aws_resource_id, metric_name, promoted_severity, environment,
        group_key, pending["first_breach_at"], metric_value, threshold_value,
        metric_value, threshold_value,
        1 if silence_reason else 0, silence_reason,
    ))
    new_alert_id = cursor.lastrowid
    stats["new"] += 1
    _clear_pending(cursor, aws_account_id, aws_resource_id, metric_name)

    if silence_reason:
        return publishes   # born silenced by a maintenance window: no toast/sound/page
    region = row["region"] or row["default_region"]
    account_name = row["account_name"]
    # Priority for the popup and the channel messages (PRIORITY_ENABLED). Same rule and same inputs as the
    # end-of-cycle refresh (environment label + severity + Criticality tag), so the popup never disagrees
    # with the Alerts page. A failure here only means the popup carries no priority.
    new_priority = None
    if _priority.enabled():
        try:
            new_priority = _priority.compute_priority(environment, promoted_severity, row.get("tags"))
        except Exception as e:
            logger.warning(f"Alert priority for popup failed: {e}")
    publishes.append(lambda: publish_alert(
        alert_id     = new_alert_id,
        severity     = promoted_severity,
        metric       = metric_name,
        value        = metric_value,
        threshold    = threshold_value,
        account_id   = aws_account_id,
        account_name = account_name,
        region       = region,
        priority     = new_priority,
    ))

    def _notify_channels():
        # Configured notification channels (audit C9). Runs after commit with the other publishes;
        # a failure here is logged by the caller and can never affect evaluation.
        from datetime import datetime as _dt
        from app.notifications.sender import notify_alert_event
        notify_alert_event("opened", {
            "id": new_alert_id, "severity": promoted_severity, "metric_name": metric_name,
            "resource_id": aws_resource_id, "account_name": account_name,
            "aws_account_id": aws_account_id, "value": metric_value, "threshold": threshold_value,
            "silenced": False, "priority": new_priority, "region": region,
            "triggered_at": _dt.utcnow(),
        })
    publishes.append(_notify_channels)

    def _rule_mail():
        # Email rules (Email & Reports centre). Runs after commit with the other publishes and only QUEUES the job:
        # the database lookups and the SMTP send happen on the rule worker thread, never in the evaluation loop.
        from app.email import rule_dispatch
        rule_dispatch.enqueue_alert_event("alert_opened", {
            "id": new_alert_id, "severity": promoted_severity, "metric_name": metric_name,
            "resource_id": aws_resource_id, "account_name": account_name, "aws_account_id": aws_account_id,
            "value": metric_value, "threshold": threshold_value, "silenced": False, "priority": new_priority,
        })
    publishes.append(_rule_mail)
    return publishes
