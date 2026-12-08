#!/usr/bin/env python3
"""
Set the Azure / GCP environment keys in .env safely (idempotent, keeps a timestamped backup, never prints secrets).

    python3 scripts/enable_multicloud_env.py                       # PROD: turn billed cost on
    python3 scripts/enable_multicloud_env.py --gcp-billing-table PROJECT.DATASET.TABLE
    python3 scripts/enable_multicloud_env.py --dry-run             # show what would change, write nothing

Only these keys are ever touched: ACTUAL_COST_ENABLED, GCP_BILLING_EXPORT_TABLE, GCP_BILLING_JOB_PROJECT. It does not
restart the service; it prints the command. Existing values are replaced in place (a commented example line is left alone).
"""
import argparse
import re
import shutil
import sys
import time
from pathlib import Path

TABLE_RE = re.compile(r"^[A-Za-z0-9_\-:.]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+$")   # same rule as app/cloud_cost.py


def set_key(lines, key, value):
    """Return (new_lines, action) where action is 'added', 'changed' or 'unchanged'."""
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=(.*)$")
    for i, ln in enumerate(lines):
        m = pat.match(ln)
        if m:
            if m.group(1).strip().strip("'\"") == value:
                return lines, "unchanged"
            out = list(lines)
            out[i] = f"{key}={value}"
            return out, "changed"
    out = list(lines)
    if out and out[-1].strip():
        out.append("")
    out.append(f"{key}={value}")
    return out, "added"


def apply(text, wanted):
    lines = text.splitlines()
    actions = {}
    for k, v in wanted.items():
        lines, actions[k] = set_key(lines, k, v)
    return "\n".join(lines) + "\n", actions


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file", default=str(Path(__file__).resolve().parent.parent / ".env"))
    ap.add_argument("--no-cost", action="store_true", help="do not set ACTUAL_COST_ENABLED=1 (use on DEV)")
    ap.add_argument("--gcp-billing-table", help="BigQuery billing export table, project.dataset.table")
    ap.add_argument("--gcp-billing-job-project", help="project that runs the BigQuery query")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    wanted = {}
    if not a.no_cost:
        wanted["ACTUAL_COST_ENABLED"] = "1"
    if a.gcp_billing_table:
        t = a.gcp_billing_table.strip().strip("`")
        if not TABLE_RE.match(t):
            print(f"ERROR: {a.gcp_billing_table!r} is not project.dataset.table", file=sys.stderr)
            return 2
        wanted["GCP_BILLING_EXPORT_TABLE"] = t
    if a.gcp_billing_job_project:
        wanted["GCP_BILLING_JOB_PROJECT"] = a.gcp_billing_job_project.strip()
    if not wanted:
        print("nothing to set")
        return 0

    path = Path(a.env_file)
    if not path.is_file():
        print(f"ERROR: {path} not found", file=sys.stderr)
        return 2
    new_text, actions = apply(path.read_text(), wanted)
    for k, act in actions.items():
        print(f"  {k}: {act}")
    if all(v == "unchanged" for v in actions.values()):
        print("already up to date; no restart needed")
        return 0
    if a.dry_run:
        print("dry run: nothing written")
        return 0
    backup = path.with_name(path.name + f".bak.{time.strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(path, backup)
    path.write_text(new_text)
    print(f"written (backup: {backup.name}). Restart to apply: sudo systemctl restart monitoring-hub")
    return 0


if __name__ == "__main__":
    sys.exit(main())
