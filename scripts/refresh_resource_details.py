#!/usr/bin/env python3
"""Fill resource_details now instead of waiting for the next discovery run (app/inventory_details.py).
Run from the app folder:  python scripts/refresh_resource_details.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from app.collector.discovery.runner import _get_active_accounts, _get_session  # noqa: E402
from app.inventory_details import sync_details  # noqa: E402

for account in _get_active_accounts():
    session = _get_session(account)
    if not session:
        print(f"[SKIP] {account['account_name']}: no AWS session")
        continue
    count, failed = sync_details(session, account, account.get("default_region") or "ap-south-1")
    print(f"[{'OK' if count else 'FAIL'}] {account['account_name']}: {count} resources described")
    for line in failed:
        print(f"       not read - {line}")
