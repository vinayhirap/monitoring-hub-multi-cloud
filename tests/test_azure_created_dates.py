"""Azure creation dates for the Resources page and report."""
from datetime import datetime
from types import SimpleNamespace

from app import cloud_catalog
from app.providers.azure.details import created_dates


def test_dates_are_keyed_without_regard_to_case_and_missing_ones_are_skipped():
    items = [SimpleNamespace(id="/subscriptions/S/resourceGroups/RG/x", created_time=datetime(2026, 5, 13, 9)),
             SimpleNamespace(id="/subscriptions/S/y", created_time=None)]
    client = SimpleNamespace(resources=SimpleNamespace(list=lambda expand: items))
    assert created_dates(client) == {"/subscriptions/s/resourcegroups/rg/x": "2026-05-13"}


def test_a_stored_date_keeps_azure_tags_and_resource_group():
    row = {"provider": "azure", "resource_type": "vm", "account_id": 1, "account_name": "A", "name": "vm1",
           "resource_id": "/subscriptions/s/resourceGroups/RG/providers/Microsoft.Compute/virtualMachines/vm1",
           "region": "southindia", "instance_state": None, "tags": '{"owner": "me"}'}
    out = cloud_catalog.describe(row, {"created": "2026-05-13"})
    assert (out["created"], out["tagged"], out["config"]) == ("2026-05-13", "Yes", "Resource group RG")
