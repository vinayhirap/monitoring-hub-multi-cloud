"""
app/auth/authorization.py

Centralized authorization service for scope-based RBAC. Nothing
outside this module should reason about roles/scopes/groups directly
-- every "can this user do X" or "what accounts/regions can this user
see" decision routes through here. Scattering this logic through
controllers is exactly what leads to one endpoint enforcing it
correctly and another forgetting.

Terminology:
  - "role" (admin/editor/viewer) answers WHAT a user can do.
  - "scope" (cloud/account/region/resource) answers WHERE they can do it.
  - "group" (L1/L2/L3 org unit) is a reusable BUNDLE of scope, applied
    to every user who is a member of it, or a member of one of its
    descendant groups. See get_effective_scope for the inheritance
    rule.
  - "effective scope" = the union of a user's own access_scopes rows
    PLUS every group_policies row attached to any group the user
    belongs to or any ANCESTOR of that group. Admins have implicit
    full effective scope and never need rows here -- this module
    always checks role == "admin" first and short-circuits.

GROUP HIERARCHY (L1 / L2 / L3)
  L1 -- top-level org unit, no parent (e.g. "APAC", "Platform-Eng").
  L2 -- child of exactly one L1 (e.g. "APAC" -> "India-NOC").
  L3 -- child of exactly one L2 (e.g. "India-NOC" -> "L3-OnCall").

  A user placed in an L3 group inherits that L3 group's OWN policy
  PLUS its L2 parent's PLUS its L1 grandparent's -- ADDITIVE (union),
  not restrictive (not an SCP-style narrowing). This mirrors how
  AWS IAM Identity Center permission sets attached at different OU
  levels all apply to a principal beneath them, and matches the
  "tiered support" mental model (L1/L2/L3) this was built for: an L3
  on-call engineer should see everything their L2 team and L1 org see,
  plus whatever extra the L3 tier itself was granted -- never less.

  Groups are a scope container ONLY. Membership never changes a
  user's role (admin/editor/viewer) -- role is always assigned
  deliberately and independently of which group(s) someone belongs
  to. (An earlier version of this system auto-set role from group
  level via a GROUP_LEVEL_ROLE mapping; that was removed because it
  silently granted full Admin on joining an L3 group and never
  revoked it on leaving one -- a real, permanent privilege-escalation
  bug, not just a naming confusion.)

  Every group policy, at any level, is itself account/region specific
  (same shape as a user's own access_scopes row) -- there is no
  "whole cloud, every account, every region" grant implied merely by
  being high in the hierarchy. An L1 group with no policies attached
  grants nothing on its own; it only becomes meaningful once policies
  are attached to it (or to one of its descendants).
"""
import json
import logging
from dataclasses import dataclass
from typing import Optional

from app.db import get_connection

logger = logging.getLogger(__name__)

FULL_ACCESS = "FULL_ACCESS"  # sentinel: this user's effective scope is "everything"

ROLE_RANK = {"viewer": 0, "editor": 1, "admin": 2}

GROUP_LEVELS = ("L1", "L2", "L3")
# What level a group's parent MUST be, keyed by the child's own level.
# L1 -> None (top of the tree, no parent allowed).
GROUP_PARENT_LEVEL = {"L1": None, "L2": "L1", "L3": "L2"}

# NOTE: there is deliberately no L1/L2/L3 -> role mapping here anymore.
# A prior version (GROUP_LEVEL_ROLE) auto-set a user's role based on
# which group they joined, which meant joining an L3 group silently
# granted full system Admin with no corresponding revoke when removed
# -- a real privilege-escalation bug. Groups now only ever grant scope
# (via group_policies, resolved in get_effective_scope below); role is
# always assigned deliberately via app/api/admin/users.py.


@dataclass
class ScopeGrant:
    id: int
    user_id: Optional[int]
    cloud: str
    account_ref_id: Optional[int]     # None = every account under `cloud`
    regions: Optional[list]           # None/[] = every region
    resource_groups: Optional[list]
    resource_types: Optional[list]
    resource_ids: Optional[list]
    granted_by: int
    # Provenance -- purely informational, never consulted by the
    # containment/allow logic below (scope_within etc. treat a
    # group-inherited grant exactly the same as a directly-assigned
    # one). Lets callers (serialize_scope, the admin UI) explain WHY a
    # user has a given grant without a second query.
    source: str = "user"              # "user" | "group"
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    group_level: Optional[str] = None
    # source == "binding": a v2 role binding (RBAC Administration) -- `id`
    # is then the role_bindings.id, and these say which role / scope label.
    binding_role: Optional[str] = None
    binding_scope_label: Optional[str] = None


def _parse_json_list(value):
    """
    Unlike rbac.py's _json_list, this previously did not catch a
    malformed JSON value (json.loads on a corrupt access_scopes /
    group_policies column) -- the exception propagated straight out of
    get_effective_scope with the connection open (see the try/finally
    fix above), and would have surfaced as a raw, uncaught 500 rather
    than a scope resolving to "no access". Now matches rbac.py's
    fail-closed behaviour: an unparsable value is treated the same as
    a missing one, and the fact that it happened is logged so a
    corrupt row still gets noticed and fixed.
    """
    if value is None:
        return None
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        logger.warning("authorization: unparsable JSON scope value %r", value)
        return None
    return parsed if parsed else None


# ─────────────────────────────────────────────────────────────────────────
# Group hierarchy helpers
# ─────────────────────────────────────────────────────────────────────────

def get_group(conn, group_id: int) -> Optional[dict]:
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, name, level, parent_group_id, description, created_by, created_at "
        "FROM org_groups WHERE id = %s",
        (group_id,),
    )
    row = cursor.fetchone()
    cursor.close()
    return row


def get_group_chain(conn, group_id: int) -> list:
    """
    Returns [self, parent, grandparent, ...] up to the L1 root,
    closest first. Walked in a plain Python loop rather than a
    recursive CTE -- the hierarchy is capped at exactly three levels
    by construction (L1/L2/L3, enforced in validate_group_level_and_parent),
    so a loop is simpler and doesn't depend on recursive-CTE support
    being available in every MySQL deployment this runs against. The
    `seen` guard is a defensive backstop against a corrupted
    parent_group_id cycle, not something that should ever trigger.
    """
    chain = []
    current_id = group_id
    seen = set()
    while current_id is not None and current_id not in seen:
        seen.add(current_id)
        g = get_group(conn, current_id)
        if not g:
            break
        chain.append(g)
        current_id = g["parent_group_id"]
    return chain


def get_user_group_memberships(conn, user_id: int) -> list:
    """Direct (non-inherited) group ids this user is a member of."""
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT group_id FROM user_group_memberships WHERE user_id = %s",
        (user_id,),
    )
    rows = cursor.fetchall()
    cursor.close()
    return [r["group_id"] for r in rows]


def get_user_effective_groups(user_id: int) -> list:
    """
    Every group this user's group-derived access is drawn from: each
    group they're a direct member of, PLUS every ancestor of each of
    those groups, deduplicated. Shared by get_effective_scope and the
    /api/groups/users/{id}/groups introspection endpoint so the two
    can never drift apart.
    """
    conn = get_connection()
    try:
        direct_ids = get_user_group_memberships(conn, user_id)
        by_id = {}
        for gid in direct_ids:
            for g in get_group_chain(conn, gid):
                by_id[g["id"]] = g
        return list(by_id.values())
    finally:
        conn.close()


def _group_policy_rows(conn, group_ids: list) -> list:
    if not group_ids:
        return []
    placeholders = ",".join(["%s"] * len(group_ids))
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        f"SELECT gp.id, gp.group_id, gp.cloud, gp.account_ref_id, gp.regions, "
        f"gp.resource_groups, gp.resource_types, gp.resource_ids, gp.granted_by, "
        f"og.name AS group_name, og.level AS group_level "
        f"FROM group_policies gp JOIN org_groups og ON og.id = gp.group_id "
        f"WHERE gp.group_id IN ({placeholders})",
        tuple(group_ids),
    )
    rows = cursor.fetchall()
    cursor.close()
    return rows


def validate_group_level_and_parent(conn, level: str, parent_group_id: Optional[int]) -> Optional[str]:
    """
    Structural validation for creating a group. Returns an error
    string, or None if valid.
      - level must be one of L1/L2/L3.
      - L1 groups must have no parent.
      - L2 groups must have a parent that exists and is an L1.
      - L3 groups must have a parent that exists and is an L2.
    This is what keeps the hierarchy exactly three levels deep and
    prevents e.g. an L3 being parented directly under an L1, which
    would break the "inherit everything above you" guarantee callers
    of get_effective_scope rely on.
    """
    if level not in GROUP_LEVELS:
        return f"Invalid level '{level}' \u2014 must be one of {', '.join(GROUP_LEVELS)}"

    expected_parent_level = GROUP_PARENT_LEVEL[level]
    if expected_parent_level is None:
        if parent_group_id is not None:
            return "L1 groups are top-level and cannot have a parent_group_id"
        return None

    if parent_group_id is None:
        return f"{level} groups require a parent_group_id (an existing {expected_parent_level} group)"

    parent = get_group(conn, parent_group_id)
    if not parent:
        return f"parent_group_id {parent_group_id} does not exist"
    if parent["level"] != expected_parent_level:
        return (
            f"{level} groups must be parented under an {expected_parent_level} group "
            f"(parent_group_id {parent_group_id} is level {parent['level']})"
        )
    return None


# ─────────────────────────────────────────────────────────────────────────
# Effective scope resolution
# ─────────────────────────────────────────────────────────────────────────

# Scope columns the data layer cannot enforce. A binding whose scope sets any
# of them is SKIPPED (fail closed): ignoring the restriction would hand the
# user MORE access than the scope describes.
_UNENFORCED_SCOPE_COLUMNS = ("services", "resource_groups", "resource_ids", "tag_selector")


def _binding_scope_grants(conn, user_id: int, group_ids: list) -> list:
    """
    v2 role bindings -> ScopeGrants, so a binding created in Access Control
    (user or group principal, optional expiry, cloud/account/region scope)
    actually changes what the user can see, through the SAME choke point
    every data endpoint already uses (get_effective_scope /
    get_accessible_account_ids). No endpoint needed converting.

    WHAT THIS DOES AND DOES NOT DO
      + Grants DATA VISIBILITY (which accounts / regions) -- enforced everywhere.
      - Does NOT raise the user's permissions above their base role: a viewer
        bound to the Administrator role still has viewer permissions. Route
        gates carry no account context, so per-scope permission elevation
        cannot be applied safely there.
      - Never yields FULL_ACCESS, whatever the bound role (admin-rank
        included); only users.role == 'admin' does.
      - Expired bindings are ignored (UTC).
      - Any failure reading bindings returns [] -- i.e. LESS access, never more.
    """
    try:
        cursor = conn.cursor(dictionary=True)
        clauses, params = ["(b.principal_type = 'user' AND b.principal_id = %s)"], [user_id]
        if group_ids:
            clauses.append("(b.principal_type = 'group' AND b.principal_id IN (%s))"
                           % ",".join(["%s"] * len(group_ids)))
            params.extend(group_ids)
        cursor.execute(
            "SELECT b.id, b.granted_by, r.role_key, s.label, s.cloud, s.account_ref_id, s.regions, "
            "s.services, s.resource_groups, s.resource_ids, s.tag_selector, "
            "COALESCE(a.provider, 'aws') AS account_cloud "
            "FROM role_bindings b "
            "JOIN roles r ON r.id = b.role_id "
            "JOIN rbac_scopes s ON s.id = b.scope_id "
            "LEFT JOIN aws_accounts a ON a.id = s.account_ref_id "
            "WHERE (" + " OR ".join(clauses) + ") "
            "AND (b.expires_at IS NULL OR b.expires_at > UTC_TIMESTAMP())",
            tuple(params),
        )
        rows = cursor.fetchall()

        all_clouds = None
        grants = []
        for r in rows:
            if any(_parse_json_list(r.get(c)) for c in _UNENFORCED_SCOPE_COLUMNS):
                logger.warning("authorization: binding %s skipped -- its scope %r sets a restriction "
                               "the data layer cannot enforce", r["id"], r["label"])
                continue
            regions = _parse_json_list(r["regions"])
            if r["account_ref_id"] is not None:
                clouds = [r["cloud"] or r["account_cloud"]]
            elif r["cloud"]:
                clouds = [r["cloud"]]
            else:  # "Organization (all clouds)": one all-accounts grant per cloud
                if all_clouds is None:
                    cursor.execute("SELECT DISTINCT COALESCE(provider, 'aws') AS c FROM aws_accounts")
                    all_clouds = [x["c"] for x in cursor.fetchall()] or ["aws"]
                clouds = all_clouds
            for cloud in clouds:
                grants.append(ScopeGrant(
                    id=r["id"], user_id=user_id, cloud=cloud, account_ref_id=r["account_ref_id"],
                    regions=regions, resource_groups=None, resource_types=None, resource_ids=None,
                    granted_by=r["granted_by"], source="binding",
                    binding_role=r["role_key"], binding_scope_label=r["label"],
                ))
        cursor.close()
        return grants
    except Exception as exc:  # fail closed: lose binding grants, never gain access
        logger.warning("authorization: could not read role bindings for user %s: %s", user_id, exc)
        return []


def get_effective_scope(user: dict):
    """
    Returns FULL_ACCESS for admins, or list[ScopeGrant] for
    editor/viewer -- the UNION of:
      1. the user's own access_scopes rows (source="user"), and
      2. every group_policies row attached to any group the user is a
         direct member of, OR to any ANCESTOR of that group
         (source="group") -- this is the L1/L2/L3 inheritance:
         membership in an L3 group pulls in that L3's own policy plus
         its L2 parent's plus its L1 grandparent's.
      3. active (unexpired) v2 role bindings on the user or on any group in
         that same inheritance chain (source="binding") -- see
         _binding_scope_grants for exactly what a binding does and doesn't grant.
    An empty combined list still means no access to anything -- deny
    by default is unchanged from Phase 1.
    """
    if user["role"] == "admin":
        return FULL_ACCESS

    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, user_id, cloud, account_ref_id, regions, resource_groups, "
            "resource_types, resource_ids, granted_by FROM access_scopes WHERE user_id = %s",
            (user["id"],),
        )
        own_rows = cursor.fetchall()
        cursor.close()

        grants = [
            ScopeGrant(
                id=r["id"], user_id=r["user_id"], cloud=r["cloud"],
                account_ref_id=r["account_ref_id"],
                regions=_parse_json_list(r["regions"]),
                resource_groups=_parse_json_list(r["resource_groups"]),
                resource_types=_parse_json_list(r["resource_types"]),
                resource_ids=_parse_json_list(r["resource_ids"]),
                granted_by=r["granted_by"], source="user",
            )
            for r in own_rows
        ]

        direct_group_ids = get_user_group_memberships(conn, user["id"])
        inherited_group_ids = set()
        for gid in direct_group_ids:
            for g in get_group_chain(conn, gid):
                inherited_group_ids.add(g["id"])

        for r in _group_policy_rows(conn, list(inherited_group_ids)):
            grants.append(ScopeGrant(
                id=r["id"], user_id=user["id"], cloud=r["cloud"],
                account_ref_id=r["account_ref_id"],
                regions=_parse_json_list(r["regions"]),
                resource_groups=_parse_json_list(r["resource_groups"]),
                resource_types=_parse_json_list(r["resource_types"]),
                resource_ids=_parse_json_list(r["resource_ids"]),
                granted_by=r["granted_by"], source="group",
                group_id=r["group_id"], group_name=r["group_name"],
                group_level=r["group_level"],
            ))

        grants.extend(_binding_scope_grants(conn, user["id"], list(inherited_group_ids)))
        return grants
    finally:
        conn.close()


def get_accessible_account_ids(user: dict) -> Optional[set]:
    """
    None => FULL_ACCESS, caller should not filter by account at all.
    A set (possibly empty) => exactly the aws_accounts.id values this
    user may see (via their own grants and/or group membership).
    Empty set means "no accounts", not "unfiltered" -- callers must
    treat None and set() differently.
    """
    scope = get_effective_scope(user)
    if scope == FULL_ACCESS:
        return None
    if not scope:
        return set()

    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id, provider FROM aws_accounts")
        all_accounts = cursor.fetchall()
        cursor.close()
    finally:
        conn.close()

    explicit_ids = {g.account_ref_id for g in scope if g.account_ref_id is not None}
    wildcard_clouds = {g.cloud for g in scope if g.account_ref_id is None}

    return {
        acc["id"] for acc in all_accounts
        if acc["id"] in explicit_ids or acc["provider"] in wildcard_clouds
    }


def get_accessible_regions_for_account(user: dict, account_id: int) -> Optional[set]:
    """
    None => unrestricted (all regions). A set => only these regions.
    Caller must have already confirmed account_id is accessible at all
    via get_accessible_account_ids -- this only answers the region
    question for an account the user can already see. Region grants
    from group membership are folded in automatically since this reads
    from get_effective_scope.
    """
    scope = get_effective_scope(user)
    if scope == FULL_ACCESS:
        return None

    regions = set()
    for g in scope:
        if g.account_ref_id is not None and g.account_ref_id != account_id:
            continue
        if not g.regions:
            return None  # this grant covers ALL regions for this account
        regions.update(g.regions)
    return regions


def can_manage_role(actor: dict, target_role: str) -> bool:
    """ADMIN manages editor + viewer. EDITOR manages VIEWER only. VIEWER manages nobody."""
    if actor["role"] == "admin":
        return True
    if actor["role"] == "editor":
        return target_role == "viewer"
    return False


def _covers(actor_list: Optional[list], requested_list: Optional[list]) -> bool:
    """
    actor_list None/empty => actor is unrestricted on this dimension,
    covers anything requested. Otherwise the requested list must be a
    non-empty, explicit subset of actor_list -- requesting "no
    restriction" on a dimension the actor themselves doesn't have
    unrestricted would BE the escalation.
    """
    if not actor_list:
        return True
    if not requested_list:
        return False
    return set(requested_list).issubset(set(actor_list))


def _single_scope_within(requested: dict, actor_scope: list) -> bool:
    req_cloud = requested.get("cloud")
    req_account = requested.get("account_ref_id")

    for grant in actor_scope:
        if grant.cloud != req_cloud:
            continue
        if grant.account_ref_id is not None and grant.account_ref_id != req_account:
            continue
        # grant.account_ref_id is None => actor covers every account
        # under this cloud, so any requested account (including
        # "every account", i.e. req_account is also None) is covered.
        if not _covers(grant.regions, requested.get("regions")):
            continue
        if not _covers(grant.resource_groups, requested.get("resource_groups")):
            continue
        if not _covers(grant.resource_types, requested.get("resource_types")):
            continue
        if not _covers(grant.resource_ids, requested.get("resource_ids")):
            continue
        return True
    return False


def scope_within(requested_scopes: list, actor_scope) -> bool:
    """
    THE privilege-escalation gate. True iff every dict in
    requested_scopes is fully covered by some single grant in the
    actor's own effective scope (their direct grants AND anything they
    have via group membership -- get_effective_scope already merged
    those before this is called). Admin (FULL_ACCESS) can grant
    anything. An editor can never grant a viewer more than the editor
    themselves effectively has, regardless of whether the editor's own
    access came from a direct grant or from a group.
    """
    if actor_scope == FULL_ACCESS:
        return True
    if not requested_scopes:
        return False
    return all(_single_scope_within(req, actor_scope) for req in requested_scopes)


def validate_scope_shape(scope: dict, valid_account_ids_by_cloud: dict) -> Optional[str]:
    """
    Structural/referential validation of a single requested scope dict
    BEFORE it's checked against the actor's own scope. Returns an
    error string, or None if valid. Used identically for a user's own
    access_scopes rows and for group_policies rows -- the two tables
    are schema-identical on purpose.
    valid_account_ids_by_cloud: {"aws": {1,2,3}, "azure": {...}, ...}
    """
    cloud = scope.get("cloud")
    if cloud not in ("aws", "azure", "gcp", "onprem"):
        return f"Invalid cloud '{cloud}' \u2014 must be aws, azure, gcp, or onprem"

    account_ref_id = scope.get("account_ref_id")
    if account_ref_id is not None:
        if account_ref_id not in valid_account_ids_by_cloud.get(cloud, set()):
            return f"account_ref_id {account_ref_id} does not exist under cloud '{cloud}'"

    for field_name in ("regions", "resource_groups", "resource_types", "resource_ids"):
        value = scope.get(field_name)
        if value is not None and not isinstance(value, list):
            return f"{field_name} must be a list or null"

    return None


def serialize_scope(user: dict):
    """Used by GET /api/auth/me, GET /api/users/{id}/access, and the
    access-management UI. Returns the sentinel string for admins, or a
    JSON-serializable list for everyone else -- each entry now also
    says WHERE it came from (a direct grant, or a specific group at a
    specific level), so the UI can render "via India-NOC (L2)" instead
    of just a flat, unexplained list of scopes."""
    scope = get_effective_scope(user)
    if scope == FULL_ACCESS:
        return FULL_ACCESS
    return [
        {
            "id": g.id, "cloud": g.cloud, "account_ref_id": g.account_ref_id,
            "regions": g.regions, "resource_groups": g.resource_groups,
            "resource_types": g.resource_types, "resource_ids": g.resource_ids,
            "granted_by": g.granted_by, "source": g.source,
            "group_id": g.group_id, "group_name": g.group_name,
            "group_level": g.group_level,
            "binding_role": g.binding_role, "binding_scope_label": g.binding_scope_label,
        }
        for g in scope
    ]


def require_org_wide(user: dict, what: str = "This") -> None:
    """403 unless the caller's effective scope is every account (admins, or an
    unrestricted grant). For endpoints whose data is NOT filtered per account
    (billing totals, org-wide settings): a scoped user holding the permission must
    not read or change what covers accounts outside their scope. Fails closed."""
    if get_accessible_account_ids(user) is not None:
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail=f"{what} covers every account, so it needs organisation-wide access")
