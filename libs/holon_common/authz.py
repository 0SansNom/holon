"""Authorization PDP.

Two engines behind one interface: SpiceDB is the sole authority on
relational grants (ReBAC); OPA can only narrow what SpiceDB already
granted, never widen it (evaluation order is ReBAC then ABAC,
always). Every decision carries its reason.

Delegation: when the acting principal declares `on_behalf_of`,
`authorize` grants only the **intersection** of the agent's own ReBAC
grant and its mandant's — an agent can never exceed its mandant. ABAC
still evaluates the acting principal's own attributes, not the mandant's.

`authorize()` caches **denials** for `decision_cache_ttl_seconds`, keyed
on everything the decision actually depends on (principal, mandant,
country, resource, permission, resource attributes). Allows are never
cached: a grant always re-checks SpiceDB, so a revocation is visible on
the next call and every allow is audited. A denial cache hit is an
in-process lookup and is still audited. The denial cache is an LRU of
10 000 entries.
"""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from prometheus_client import Counter

from .auth import Principal
from .audit import emit_audit
from .observability import CircuitBreaker
from .spicedb_id import spicedb_object_id

logger = logging.getLogger("holon_common.authz")

_TIMEOUT_SECONDS = 5.0
_DEFAULT_DECISION_CACHE_TTL_SECONDS = 5.0
_DENIAL_CACHE_MAX = 10_000


def _upstream_failure(exc: BaseException) -> bool:
    """Transport errors, HTTP 5xx, and 429 open the breaker. Another 4xx is the caller's bug."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return True

# Real observability for the decision cache, exposed at whichever
# service's own `/metrics`.
_DECISION_CACHE_HITS = Counter("holon_authz_decision_cache_hits_total", "Decision cache hits")
_DECISION_CACHE_MISSES = Counter("holon_authz_decision_cache_misses_total", "Decision cache misses (real SpiceDB/OPA round trip)")


@dataclass
class Decision:
    allowed: bool
    reason: str


class PermissionClient:
    def __init__(
        self,
        spicedb_url: str,
        spicedb_preshared_key: str,
        opa_url: str,
        *,
        decision_cache_ttl_seconds: float = _DEFAULT_DECISION_CACHE_TTL_SECONDS,
    ):
        self._spicedb_url = spicedb_url.rstrip("/")
        self._spicedb_headers = {"Authorization": f"Bearer {spicedb_preshared_key}"}
        self._opa_url = opa_url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=_TIMEOUT_SECONDS,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._rebac_breaker = CircuitBreaker(name="spicedb-check", failure_threshold=5, cooldown_seconds=30.0)
        self._abac_breaker = CircuitBreaker(name="opa-check", failure_threshold=5, cooldown_seconds=30.0)

        # Denial cache only. Allows always hit SpiceDB.
        self._decision_cache_ttl = decision_cache_ttl_seconds
        self._denial_cache_max = _DENIAL_CACHE_MAX
        self._decision_cache: OrderedDict[tuple, tuple[Decision, float]] = OrderedDict()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _cache_key(
        self, principal: Principal, resource_type: str, resource_urn: str, permission: str, resource_attributes: Optional[dict]
    ) -> tuple:
        return (
            principal.urn,
            principal.on_behalf_of,
            principal.country,
            principal.on_behalf_of_country,
            resource_type,
            resource_urn,
            permission,
            json.dumps(resource_attributes or {}, sort_keys=True, default=str),
        )

    def invalidate_principal(self, principal_urn: str) -> int:
        """Event-driven invalidation. Call this when
        `identity.permission.revoked` fires for `principal_urn`. Purges
        every cached decision where that URN is the acting principal *or*
        a mandant. Returns the number of entries purged.
        """
        stale_keys = [key for key in self._decision_cache if principal_urn in (key[0], key[1])]
        for key in stale_keys:
            self._decision_cache.pop(key, None)
        return len(stale_keys)

    def clear_cache(self) -> None:
        self._decision_cache.clear()

    async def write_schema(self, schema: str) -> None:
        response = await self._client.post(
            f"{self._spicedb_url}/v1/schema/write", headers=self._spicedb_headers, json={"schema": schema}
        )
        response.raise_for_status()

    async def write_relationship(
        self,
        *,
        resource_type: str,
        resource_urn: str,
        relation: str,
        subject_urn: str,
        subject_type: str = "principal",
        optional_subject_relation: Optional[str] = None,
    ) -> None:
        body = {
            "updates": [
                {
                    "operation": "OPERATION_TOUCH",
                    "relationship": {
                        "resource": {"objectType": resource_type, "objectId": _object_id(resource_urn)},
                        "relation": relation,
                        "subject": _subject(subject_type, subject_urn, optional_subject_relation),
                    },
                }
            ]
        }
        response = await self._client.post(
            f"{self._spicedb_url}/v1/relationships/write", headers=self._spicedb_headers, json=body
        )
        response.raise_for_status()

    async def delete_relationship(
        self,
        *,
        resource_type: str,
        resource_urn: str,
        relation: str,
        subject_urn: str,
        subject_type: str = "principal",
        optional_subject_relation: Optional[str] = None,
    ) -> None:
        """Revocation (`identity.permission.revoked`). Same
        `WriteRelationships` call shape as `write_relationship`, just
        `OPERATION_DELETE` instead of `OPERATION_TOUCH`.
        """
        body = {
            "updates": [
                {
                    "operation": "OPERATION_DELETE",
                    "relationship": {
                        "resource": {"objectType": resource_type, "objectId": _object_id(resource_urn)},
                        "relation": relation,
                        "subject": _subject(subject_type, subject_urn, optional_subject_relation),
                    },
                }
            ]
        }
        response = await self._client.post(
            f"{self._spicedb_url}/v1/relationships/write", headers=self._spicedb_headers, json=body
        )
        response.raise_for_status()

    async def set_single_subject(
        self,
        *,
        resource_type: str,
        resource_urn: str,
        relation: str,
        subject_type: str,
        subject_urn: Optional[str],
    ) -> None:
        """Make `subject_urn` the only subject of a single-valued relation
        such as `parent_project`, or clear the relation when it is None.

        Relationships are additive (`OPERATION_TOUCH`), so a Postgres column
        that moves to a new value leaves the old edge behind unless it is
        deleted. The touch and the deletes go in one `WriteRelationships`
        call, which SpiceDB applies atomically. Stale edges are deleted
        exactly as read: their subject ids are already encoded and must not
        go through `spicedb_object_id` again.
        """
        existing = await self.read_relationships(
            resource_type=resource_type, resource_urn=resource_urn, relation=relation
        )
        target = _subject(subject_type, subject_urn) if subject_urn is not None else None
        stale = [rel for rel in existing if target is None or rel["subject"].get("object") != target["object"]]
        if not stale and (target is None or existing):
            return
        updates: list[dict] = [{"operation": "OPERATION_DELETE", "relationship": rel} for rel in stale]
        if target is not None:
            updates.append(
                {
                    "operation": "OPERATION_TOUCH",
                    "relationship": {
                        "resource": {"objectType": resource_type, "objectId": _object_id(resource_urn)},
                        "relation": relation,
                        "subject": target,
                    },
                }
            )
        response = await self._client.post(
            f"{self._spicedb_url}/v1/relationships/write", headers=self._spicedb_headers, json={"updates": updates}
        )
        response.raise_for_status()

    async def read_relationships(
        self,
        *,
        resource_type: str,
        resource_urn: Optional[str] = None,
        relation: Optional[str] = None,
        subject_urn: Optional[str] = None,
    ) -> list[dict]:
        """Enumerates existing relationships for a resource — used by
        project re-scoping (`_link_object_type_to_project`) to find and
        delete a stale `parent_project` edge before writing the current
        one: relationships are additive (`OPERATION_TOUCH`), so nothing
        prunes an old edge on its own when a single-valued Postgres
        column like `object_type.project_urn` moves on to a new value.
        The gateway streams one JSON object per line rather than a JSON
        array. Fully consistent on purpose: the default minimize-latency
        consistency serves from a quantized revision window that lags
        writes by seconds, which made a grant/revoke briefly invisible
        to the governance listings built on this — unacceptable for an
        "is the revocation effective?" view, and `check_rebac` already
        pays the same fully-consistent cost for every decision.
        """
        relationship_filter: dict[str, Any] = {"resourceType": resource_type}
        if resource_urn is not None:
            relationship_filter["optionalResourceId"] = _object_id(resource_urn)
        if relation is not None:
            relationship_filter["optionalRelation"] = relation
        if subject_urn is not None:
            # Only this principal's tuples: SpiceDB uses the subject index
            # instead of scanning every subject of the resource.
            relationship_filter["optionalSubjectFilter"] = {
                "subjectType": "principal", "optionalSubjectId": spicedb_object_id(subject_urn)
            }
        response = await self._client.post(
            f"{self._spicedb_url}/v1/relationships/read",
            headers=self._spicedb_headers,
            json={"relationshipFilter": relationship_filter, "consistency": {"fullyConsistent": True}},
        )
        response.raise_for_status()
        relationships = []
        for line in response.text.splitlines():
            line = line.strip()
            if not line:
                continue
            relationships.append(json.loads(line)["result"]["relationship"])
        return relationships

    async def lookup_resource_ids(
        self, *, resource_type: str, permission: str, principal_urn: str
    ) -> set[str]:
        """SpiceDB LookupResources: every resource of `resource_type` on
        which `principal_urn` has `permission`.

        Returns SpiceDB object IDs (`spicedb_object_id(urn)`), not URNs —
        the encoding is not reversible. Callers match against
        `spicedb_object_id(known_urn)`.

        Used by Knowledge search to derive ReBAC entitlement tokens
        (SAS R8.6) without a CheckPermission round-trip per ObjectType.
        """
        body = {
            "resourceObjectType": resource_type,
            "permission": permission,
            "subject": {"object": {"objectType": "principal", "objectId": spicedb_object_id(principal_urn)}},
            "consistency": {"fullyConsistent": True},
        }

        async def _do() -> httpx.Response:
            response = await self._client.post(
                f"{self._spicedb_url}/v1/permissions/resources",
                headers=self._spicedb_headers,
                json=body,
            )
            response.raise_for_status()
            return response

        response = await self._rebac_breaker.call(_do, counts_as_failure=_upstream_failure)
        ids: set[str] = set()
        for line in response.text.splitlines():
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            result = payload.get("result") or payload
            resource_id = (
                result.get("resourceObjectId")
                or result.get("resource_object_id")
                or (result.get("resource") or {}).get("objectId")
                or (result.get("resource") or {}).get("object_id")
            )
            permissionship = result.get("permissionship") or ""
            # CheckPermission uses PERMISSIONSHIP_HAS_PERMISSION;
            # LookupResources uses LOOKUP_PERMISSIONSHIP_HAS_PERMISSION.
            # Empty permissionship is fail-closed — never treat an unknown
            # wire shape as a grant.
            if resource_id and "HAS_PERMISSION" in permissionship and "NO_PERMISSION" not in permissionship:
                ids.add(resource_id)
        return ids

    async def check_rebac(self, principal_urn: str, resource_type: str, resource_urn: str, permission: str) -> bool:
        body = {
            "resource": {"objectType": resource_type, "objectId": spicedb_object_id(resource_urn)},
            "permission": permission,
            "subject": {"object": {"objectType": "principal", "objectId": spicedb_object_id(principal_urn)}},
            "consistency": {"fullyConsistent": True},
        }

        async def _do() -> httpx.Response:
            response = await self._client.post(
                f"{self._spicedb_url}/v1/permissions/check", headers=self._spicedb_headers, json=body
            )
            response.raise_for_status()
            return response

        response = await self._rebac_breaker.call(_do, counts_as_failure=_upstream_failure)
        return response.json().get("permissionship") == "PERMISSIONSHIP_HAS_PERMISSION"

    async def check_rebac_bulk(
        self, principal_urn: str, resource_type: str, resource_urns: list[str], permission: str
    ) -> set[str]:
        """SpiceDB CheckBulkPermissions: the subset of `resource_urns` on which
        `principal_urn` has `permission`, in one round-trip per 100. An item
        that errors counts as denied."""
        allowed: set[str] = set()
        subject = {"object": {"objectType": "principal", "objectId": spicedb_object_id(principal_urn)}}
        for offset in range(0, len(resource_urns), 100):
            chunk = resource_urns[offset : offset + 100]
            by_id = {spicedb_object_id(urn): urn for urn in chunk}
            body = {
                "consistency": {"fullyConsistent": True},
                "items": [
                    {
                        "resource": {"objectType": resource_type, "objectId": object_id},
                        "permission": permission,
                        "subject": subject,
                    }
                    for object_id in by_id
                ],
            }

            async def _do(body=body) -> httpx.Response:
                response = await self._client.post(
                    f"{self._spicedb_url}/v1/permissions/checkbulk", headers=self._spicedb_headers, json=body
                )
                response.raise_for_status()
                return response

            response = await self._rebac_breaker.call(_do, counts_as_failure=_upstream_failure)
            for pair in response.json().get("pairs") or []:
                item = pair.get("item") or {}
                if item.get("permissionship") != "PERMISSIONSHIP_HAS_PERMISSION":
                    continue
                object_id = ((pair.get("request") or {}).get("resource") or {}).get("objectId")
                if object_id in by_id:
                    allowed.add(by_id[object_id])
        return allowed

    async def _opa_allow(self, country: Optional[str], resource: dict) -> bool:
        async def _do() -> httpx.Response:
            response = await self._client.post(
                f"{self._opa_url}/v1/data/holon/authz/allow",
                json={"input": {"principal": {"country": country}, "resource": resource}},
            )
            response.raise_for_status()
            return response

        response = await self._abac_breaker.call(_do, counts_as_failure=_upstream_failure)
        return response.json().get("result", False)

    async def check_abac(self, principal: Principal, resource: dict) -> bool:
        if not await self._opa_allow(principal.country, resource):
            return False
        if principal.on_behalf_of is not None:
            # Never let a delegated agent bypass the mandant's ABAC country restriction.
            return await self._opa_allow(principal.on_behalf_of_country, resource)
        return True

    async def get_policy_data(self, path: str) -> Any:
        """Reads an arbitrary rego rule's value straight from OPA's own
        data API (`GET /v1/data/{path}`) — for policy *data* a caller
        needs to mirror elsewhere (e.g. `search.py`'s entitlement tokens,
        which need `holon.authz.allowed_countries` to build per-document
        tokens, not to evaluate a per-request `allow` decision). Exists
        so that mirroring reads the live policy instead of a hand-copied
        Python literal that can silently drift from `docker/opa/holon.rego`.
        Knowledge search no longer snapshots this set: confidential
        visibility is `check_abac` at query time (`knowledge.app.policy`).
        """
        response = await self._client.get(f"{self._opa_url}/v1/data/{path}")
        response.raise_for_status()
        return response.json()["result"]

    async def authorize(
        self,
        principal: Principal,
        *,
        resource_type: str,
        resource_urn: str,
        permission: str,
        resource_attributes: Optional[dict] = None,
    ) -> Decision:
        """Denial cache in front of `_authorize_uncached`. Allows are not stored."""
        cache_key = self._cache_key(principal, resource_type, resource_urn, permission, resource_attributes)
        now = time.monotonic()
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            decision, expires_at = cached
            if now < expires_at:
                self._decision_cache.move_to_end(cache_key)
                _DECISION_CACHE_HITS.inc()
                self._audit_decision(
                    decision,
                    principal,
                    resource_type=resource_type,
                    resource_urn=resource_urn,
                    permission=permission,
                    cache_hit=True,
                )
                return decision
            self._decision_cache.pop(cache_key, None)

        _DECISION_CACHE_MISSES.inc()
        decision = await self._authorize_uncached(
            principal,
            resource_type=resource_type,
            resource_urn=resource_urn,
            permission=permission,
            resource_attributes=resource_attributes,
        )
        if not decision.allowed:
            self._decision_cache[cache_key] = (decision, now + self._decision_cache_ttl)
            self._decision_cache.move_to_end(cache_key)
            while len(self._decision_cache) > self._denial_cache_max:
                self._decision_cache.popitem(last=False)
        return decision

    def _audit_decision(
        self,
        decision: Decision,
        principal: Principal,
        *,
        resource_type: str,
        resource_urn: str,
        permission: str,
        cache_hit: bool = False,
    ) -> None:
        extra = {"cacheHit": True} if cache_hit else None
        emit_audit(
            category="authz",
            action="authz.decide",
            outcome="deny" if not decision.allowed else "allow",
            tenant_id=principal.tenant_id,
            actor_urn=principal.urn,
            actor_type=principal.type,
            resource_type=resource_type,
            resource_urn=resource_urn,
            permission=permission,
            reason=decision.reason,
            extra=extra,
        )

    async def _authorize_uncached(
        self,
        principal: Principal,
        *,
        resource_type: str,
        resource_urn: str,
        permission: str,
        resource_attributes: Optional[dict] = None,
    ) -> Decision:
        """ReBAC grants, then ABAC restricts — never the other order.
        Under delegation (`on_behalf_of`), the mandant's grant is
        checked too and only the intersection is granted."""
        granted = await self.check_rebac(principal.urn, resource_type, resource_urn, permission)
        if not granted:
            decision = Decision(False, f"rebac_denied: {principal.urn} has no '{permission}' on {resource_urn}")
            logger.info("authz: %s", decision.reason)
            emit_audit(
                category="authz",
                action="authz.decide",
                outcome="deny" if not decision.allowed else "allow",
                tenant_id=principal.tenant_id,
                actor_urn=principal.urn,
                actor_type=principal.type,
                resource_type=resource_type,
                resource_urn=resource_urn,
                permission=permission,
                reason=decision.reason,
            )
            return decision

        if principal.on_behalf_of is not None:
            mandant_granted = await self.check_rebac(
                principal.on_behalf_of, resource_type, resource_urn, permission
            )
            if not mandant_granted:
                decision = Decision(
                    False,
                    f"rebac_denied: {principal.urn} acts on behalf of {principal.on_behalf_of}, "
                    f"which has no '{permission}' on {resource_urn}",
                )
                logger.info("authz: %s", decision.reason)
                emit_audit(
                    category="authz",
                    action="authz.decide",
                    outcome="deny",
                    tenant_id=principal.tenant_id,
                    actor_urn=principal.urn,
                    actor_type=principal.type,
                    resource_type=resource_type,
                    resource_urn=resource_urn,
                    permission=permission,
                    reason=decision.reason,
                )
                return decision

        allowed_by_policy = await self.check_abac(principal, resource_attributes or {})
        if not allowed_by_policy:
            decision = Decision(False, f"abac_denied: policy restricted '{permission}' on {resource_urn}")
            logger.info("authz: %s", decision.reason)
            emit_audit(
                category="authz",
                action="authz.decide",
                outcome="deny",
                tenant_id=principal.tenant_id,
                actor_urn=principal.urn,
                actor_type=principal.type,
                resource_type=resource_type,
                resource_urn=resource_urn,
                permission=permission,
                reason=decision.reason,
            )
            return decision

        decision = Decision(True, f"granted: {principal.urn} -> {permission} on {resource_urn}")
        logger.info("authz: %s", decision.reason)
        emit_audit(
            category="authz",
            action="authz.decide",
            outcome="allow",
            tenant_id=principal.tenant_id,
            actor_urn=principal.urn,
            actor_type=principal.type,
            resource_type=resource_type,
            resource_urn=resource_urn,
            permission=permission,
            reason=decision.reason,
        )
        return decision


def _subject(subject_type: str, subject_urn: str, optional_subject_relation: Optional[str] = None) -> dict:
    subject: dict[str, Any] = {"object": {"objectType": subject_type, "objectId": spicedb_object_id(subject_urn)}}
    if optional_subject_relation:
        subject["optionalRelation"] = optional_subject_relation
    return subject


_object_id = spicedb_object_id
