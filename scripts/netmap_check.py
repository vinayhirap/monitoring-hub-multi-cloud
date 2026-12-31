#!/usr/bin/env python3
"""
Read-only check after deploying the network map and report pages. Run on the server from the app directory:

    /opt/monitoring-hub/venv/bin/python3 scripts/netmap_check.py              # every active account
    /opt/monitoring-hub/venv/bin/python3 scripts/netmap_check.py --account 10

Per account: reads the network map (Describe / List calls only) and builds both reports in memory. Writes nothing.
Exit code 1 if anything failed; missing cloud permissions are shown as WARN.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv          # noqa: E402
load_dotenv(ROOT / ".env")              # before any app import: app.db reads DB_PASSWORD when it loads

from app.db import get_connection       # noqa: E402


def _query(sql, params=()):
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def check(account) -> bool:
    from app import export_reports
    from app.api.inventory import _rows
    from app.netmap.service import _collect

    provider = account.get("provider") or "aws"
    print(f"\n== [{account['id']}] {account['account_name']} ({provider})")
    good = True
    if provider in ("aws", "azure", "gcp"):
        known = {r["resource_id"]: (r["resource_type"], r["name"]) for r in _query(
            "SELECT resource_id, resource_type, name FROM resources WHERE aws_account_id = %s", (account["id"],))}
        try:
            m = _collect(account, known)
            vpcs = m["vpcs"]
            total = lambda key: sum(len(v[key]) for v in vpcs)
            print(f"  PASS  network map: {len(vpcs)} networks, {total('subnets')} subnets, {total('route_tables')} route tables, "
                  f"{total('gateways')} gateways, {len(m['resources'])} resources, {len(m['links'])} links")
            lambdas = [r for r in m["resources"] if r["type"] == "lambda"]
            if lambdas:
                wired = {x for link in m["links"] for x in (link["source"], link["target"])}
                print(f"        lambda: {len(lambdas)} total, {sum(bool(r['subnet_ids']) for r in lambdas)} in a subnet, "
                      f"{sum(r['id'] in wired for r in lambdas)} with a trigger or dependency found")
            for warning in m["warnings"]:
                print(f"  WARN  could not read: {warning}")
        except Exception as e:
            print(f"  FAIL  network map: {type(e).__name__}: {e}")
            good = False
    try:
        rows = _rows({"username": "netmap_check", "role": "admin"}, None, None, None)
        rows = [r for r in rows if r["account_id"] == account["id"]]
        pdf = export_reports.inventory_pdf(rows, scope_label=account["account_name"], filter_label="All resource types")
        export_reports.inventory_csv(rows)
        findings = _query("""SELECT f.*, a.account_name, a.provider AS account_provider FROM security_findings f
                             JOIN aws_accounts a ON a.id = f.aws_account_id WHERE f.aws_account_id = %s AND f.status = 'open'""",
                          (account["id"],))
        export_reports.findings_pdf(findings, scope_label=account["account_name"], filter_label="status open")
        export_reports.findings_csv(findings)
        print(f"  PASS  reports: {len(rows)} resources ({len(pdf) // 1024} KB PDF), {len(findings)} open findings")
    except Exception as e:
        print(f"  FAIL  reports: {type(e).__name__}: {e}")
        good = False
    return good


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account", type=int, help="aws_accounts.id")
    args = parser.parse_args()

    # The script has no signed-in user: it reads every account, like an administrator.
    from app.api import inventory
    inventory.get_accessible_account_ids = lambda _user: None

    accounts = _query("SELECT * FROM aws_accounts WHERE status = 'active' ORDER BY id")
    if args.account:
        accounts = [a for a in accounts if a["id"] == args.account]
    if not accounts:
        print("No matching active account.")
        return 1
    results = [check(a) for a in accounts]
    print(f"\n{sum(results)} of {len(results)} accounts passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
