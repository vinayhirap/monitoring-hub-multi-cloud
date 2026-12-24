from app.topology_ids import match_id_case


def test_azure_edge_ids_take_the_inventory_spelling():
    edges = [{"source_resource_id": "/subscriptions/x/resourceGroups/RG/vm", "target_resource_id": "disk-gone"}]
    match_id_case(edges, {"/subscriptions/x/resourcegroups/rg/vm"})
    assert edges[0] == {"source_resource_id": "/subscriptions/x/resourcegroups/rg/vm", "target_resource_id": "disk-gone"}
