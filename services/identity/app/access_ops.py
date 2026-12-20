"""Identity grant / revoke / outbox fan-out for ReBAC changes."""
from __future__ import annotations

import uuid

from holon_common import EventActor, EventEnvelope, HolonError, Principal, outbox
from holon_common.audit import emit_audit
from holon_common.correlation import current_correlation_id
from holon_common.spicedb_id import spicedb_object_id

from . import deps
from .governance import _access_listing, _delete_relationship_or_reraise


class _UnsetSubjectRelation:
    pass


_SUBJECT_RELATION_UNSET = _UnsetSubjectRelation()


def _grant_subject_relation(target: Principal) -> str | None:
    """Map principal to SpiceDB userset (group#member vs principal directly)."""
    return "member" if target.type == "group" else None

async def _require_grant_target(urn: str, *, tenant_id: str) -> Principal:
    target = await deps._fetch_principal(deps.pool, urn)
    if target is None:
        raise HolonError.not_found('PrincipalNotFound', f"unknown principal: {urn}")
    if target.tenant_id != tenant_id:
        raise HolonError.invalid_argument('CrossTenantPrincipal', "principal belongs to another tenant")
    return target

async def _require_group(group_urn: str) -> Principal:
    group = await deps._fetch_principal(deps.pool, group_urn)
    if group is None:
        raise HolonError.not_found("PrincipalNotFound", f"unknown principal: {group_urn}")
    if group.type != "group":
        raise HolonError.invalid_argument("NotAGroup", f"{group_urn} is not a group", urn=group_urn)
    return group

async def _enqueue_permission_event(
    *,
    event_type: str,
    target_principal_urn: str,
    resource_type: str,
    resource_urn: str,
    relation: str,
    actor: Principal,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    event_id = uuid.uuid4().hex
    tid = tenant_id or actor.tenant_id
    wid = workspace_id or deps.WORKSPACE_ID
    event = EventEnvelope(
        event_id=event_id,
        event_type=event_type,
        tenant_id=tid,
        workspace_id=wid,
        aggregate_type="Principal",
        aggregate_id=target_principal_urn,
        correlation_id=current_correlation_id() or event_id,
        partition_key=f"{tid}/{target_principal_urn}",
        producer="identity-platform@0.1.0",
        actor=EventActor(type=actor.type, urn=actor.urn, on_behalf_of=actor.on_behalf_of),
        payload={
            "principal_urn": target_principal_urn,
            "resource_type": resource_type,
            "resource_urn": resource_urn,
            "relation": relation,
        },
    )
    async with deps.pool.acquire() as conn:
        async with conn.transaction():
            await outbox.enqueue(conn, event)

async def _enqueue_principal_status_event(
    *,
    target_principal_urn: str,
    status: str,
    actor: Principal,
    tenant_id: str,
) -> dict | None:
    from .status_events import enqueue_principal_status_event

    return await enqueue_principal_status_event(
        deps.pool,
        target_principal_urn=target_principal_urn,
        status=status,
        actor=actor,
        tenant_id=tenant_id,
        workspace_id=deps.WORKSPACE_ID,
    )

async def _fanout_group_permission_event(
    group: Principal,
    *,
    event_type: str,
    resource_type: str,
    resource_urn: str,
    relation: str,
    actor: Principal,
    tenant_id: str,
    workspace_id: str | None = None,
) -> None:
    """Invalidate ReBAC permission caches for group members."""
    members = await _access_listing("principal", group.urn, {"member"})
    for member in members:
        await _enqueue_permission_event(
            event_type=event_type,
            target_principal_urn=member["principal_urn"],
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            actor=actor,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )

async def _relationship_held(
    *,
    resource_type: str,
    resource_urn: str,
    relation: str,
    subject_urn: str,
    optional_subject_relation: str | None,
) -> bool:
    """True when this exact subject already holds the relation."""
    wanted = spicedb_object_id(subject_urn)
    rows = await deps.authz.read_relationships(
        resource_type=resource_type, resource_urn=resource_urn, relation=relation, subject_urn=subject_urn,
    )
    for rel in rows:
        subject = rel.get("subject") or {}
        obj = subject.get("object") or {}
        if obj.get("objectId") != wanted or obj.get("objectType") not in (None, "principal"):
            continue
        if (subject.get("optionalRelation") or None) == (optional_subject_relation or None):
            return True
    return False


async def _held_relations(*, resource_type: str, subject_urn: str) -> set[tuple[str, str]]:
    """(resource object id, relation) pairs this principal holds directly, in one read."""
    wanted = spicedb_object_id(subject_urn)
    rows = await deps.authz.read_relationships(resource_type=resource_type, subject_urn=subject_urn)
    held: set[tuple[str, str]] = set()
    for rel in rows:
        subject = rel.get("subject") or {}
        obj = subject.get("object") or {}
        if obj.get("objectId") != wanted or subject.get("optionalRelation"):
            continue
        held.add(((rel.get("resource") or {}).get("objectId", ""), rel.get("relation", "")))
    return held


async def _apply_access_change(
    *,
    granted: bool,
    target: Principal,
    resource_type: str,
    resource_urn: str,
    relation: str,
    actor: Principal,
    tenant_id: str,
    workspace_id: str | None = None,
    audit_action: str | None = None,
    optional_subject_relation: str | None | _UnsetSubjectRelation = _SUBJECT_RELATION_UNSET,
) -> None:
    """Write or delete a grant, then enqueue, fan out groups, and audit.

    Workspace, project, group membership, and SSO sync share this tail.
    A grant that did not already exist is removed when its event cannot be
    stored. A revoke that finds nothing emits neither an event nor an audit.
    """
    event_type = "identity.permission.granted" if granted else "identity.permission.revoked"
    if optional_subject_relation is _SUBJECT_RELATION_UNSET:
        subject_relation = _grant_subject_relation(target)
    else:
        subject_relation = optional_subject_relation
    already_held = await _relationship_held(
        resource_type=resource_type,
        resource_urn=resource_urn,
        relation=relation,
        subject_urn=target.urn,
        optional_subject_relation=subject_relation,
    )
    if granted:
        await deps.authz.write_relationship(
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            subject_urn=target.urn,
            optional_subject_relation=subject_relation,
        )
    elif not already_held:
        return
    else:
        await _delete_relationship_or_reraise(
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            subject_urn=target.urn,
            optional_subject_relation=subject_relation,
        )
    try:
        await _enqueue_permission_event(
            event_type=event_type,
            target_principal_urn=target.urn,
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            actor=actor,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
    except Exception:
        if granted and not already_held:
            await _delete_relationship_or_reraise(
                resource_type=resource_type,
                resource_urn=resource_urn,
                relation=relation,
                subject_urn=target.urn,
                optional_subject_relation=subject_relation,
            )
        raise
    if target.type == "group":
        await _fanout_group_permission_event(
            target,
            event_type=event_type,
            resource_type=resource_type,
            resource_urn=resource_urn,
            relation=relation,
            actor=actor,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
    verb = "granted" if granted else "revoked"
    preposition = "to" if granted else "from"
    emit_audit(
        category="identity",
        action=audit_action or event_type,
        outcome="success",
        tenant_id=tenant_id,
        actor_urn=actor.urn,
        actor_type=actor.type,
        resource_type=resource_type,
        resource_urn=resource_urn,
        permission=relation,
        reason=f"{verb} {relation} {preposition} {target.urn}",
        extra={"targetPrincipalUrn": target.urn},
    )


async def provision_principal(
    *,
    tenant_id: str,
    type: str,
    local_name: str,
    display_name: str,
    actor: Principal | None = None,
    country: str | None = None,
    on_behalf_of: str | None = None,
    client_secret: str | None = None,
    oidc_sub: str | None = None,
    external_id: str | None = None,
) -> dict:
    """Insert a principal and the tenant#member link, with the permission event.

    The row is removed when the link or the event cannot be recorded.
    """
    from .directory import insert_principal, tenant_urn

    row = await insert_principal(
        deps.pool,
        tenant_id=tenant_id,
        type=type,
        local_name=local_name,
        display_name=display_name,
        country=country,
        on_behalf_of=on_behalf_of,
        client_secret=client_secret,
        oidc_sub=oidc_sub,
        external_id=external_id,
    )
    target = Principal(
        urn=row["urn"],
        type=row["type"],
        tenant_id=row["tenant_id"],
        display_name=row["display_name"],
        on_behalf_of=row.get("on_behalf_of"),
        country=row.get("country"),
    )
    try:
        await _apply_access_change(
            granted=True,
            target=target,
            resource_type="tenant",
            resource_urn=tenant_urn(tenant_id),
            relation="member",
            actor=actor or target,
            tenant_id=tenant_id,
            # tenant#member accepts the principal itself, including a group.
            # principal#member would be the group's users and the schema rejects it.
            optional_subject_relation=None,
        )
    except Exception:
        await deps.pool.execute("DELETE FROM principal WHERE urn = $1", row["urn"])
        raise
    return row