"""Pure helper for the topology API (no database imports, so it is testable on its own)."""


def match_id_case(edges, known_ids):
    """Azure resource ids are case-insensitive: disk.managed_by often spells the resource group differently
    from vm.id. Rewrite edge ends to the inventory's spelling so they are not shown as missing resources."""
    canonical = {k.lower(): k for k in known_ids}
    for e in edges:
        for side in ("source_resource_id", "target_resource_id"):
            if e[side] not in known_ids:
                e[side] = canonical.get(e[side].lower(), e[side])
