"""Controlled tenant alias learning from explicit human field bindings."""

import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal, TypeVar

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.admission import MemoryConflictRepository
from invoice_intelligence.application.ports.field_semantics import (
    CatalogAliasSource,
    CatalogMergeRecord,
    CatalogVersionSummary,
    FieldAliasCandidateRepository,
    FieldAliasRepository,
)
from invoice_intelligence.application.services.catalog_rules import alias_signature
from invoice_intelligence.application.services.field_semantic_catalog import (
    FieldSemanticCatalog,
)
from invoice_intelligence.application.services.field_semantic_index_projection import (
    FieldSemanticIndexProjectionService,
)
from invoice_intelligence.domain.admission import (
    MemoryConflictRecord,
    MemoryConflictStatus,
)
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasCandidate,
    FieldAliasCandidateDecision,
    FieldAliasCandidateDecisionAuthority,
    FieldAliasCandidateScope,
    FieldAliasCandidateSupport,
    FieldAliasPromotion,
    FieldAliasStatus,
    FieldAliasSupportSummary,
    FieldBindingEvidence,
    FieldContextAnchor,
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
    GlobalFieldAliasSupportSnapshot,
    normalize_field_label,
)
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    MemoryPermission,
    TrustedTenantContext,
)
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.workflow import WorkflowIdentity

SchemaT = TypeVar("SchemaT")
CONTEXT_REVISION_POLICY = "field-alias-context-revision-v1"


@dataclass(frozen=True, slots=True)
class FieldAliasLearningPolicy:
    """Versioned deterministic support and authority gates."""

    version: str
    support_window_days: int
    min_distinct_documents: int
    min_distinct_templates: int
    min_distinct_reviewers: int
    global_min_distinct_tenants: int

    def __post_init__(self) -> None:
        if not self.version.strip() or self.version != self.version.strip():
            raise ValueError("Field alias learning policy version must be normalized")
        if self.support_window_days <= 0:
            raise ValueError("Field alias support window must be positive")
        if any(
            value < 0
            for value in (
                self.min_distinct_documents,
                self.min_distinct_templates,
                self.min_distinct_reviewers,
            )
        ):
            raise ValueError("Tenant field alias support thresholds cannot be negative")
        if self.global_min_distinct_tenants < 2:
            raise ValueError("Global aliases require at least two distinct tenants")


@dataclass(frozen=True, slots=True)
class FieldAliasLearningResult:
    """Pending candidate plus current support and conflict references."""

    candidate: FieldAliasCandidate
    support: FieldAliasCandidateSupport
    support_summary: FieldAliasSupportSummary
    conflict_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CatalogMergePreview:
    digest: str
    sources: tuple[CatalogAliasSource, ...]
    projected_alias_count: int
    conflicts: tuple[str, ...]
    effective_sources: tuple[CatalogAliasSource, ...] = ()


class FieldAliasLearningService[SchemaT]:
    """Aggregate reviewed mappings without allowing them to self-promote."""

    def __init__(
        self,
        *,
        catalog: FieldSemanticCatalog[SchemaT],
        alias_repository: FieldAliasRepository,
        candidate_repository: FieldAliasCandidateRepository,
        conflict_repository: MemoryConflictRepository,
        index_projection_service: FieldSemanticIndexProjectionService[SchemaT] | None,
        policy: FieldAliasLearningPolicy,
        schema_version: str,
        fingerprint_salt: str,
        template_fingerprint_salt: str,
        global_hash_salt: str | None,
        global_hash_salt_version: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        for name, value in (
            ("fingerprint_salt", fingerprint_salt),
            ("template_fingerprint_salt", template_fingerprint_salt),
            ("global_hash_salt_version", global_hash_salt_version),
            ("schema_version", schema_version),
        ):
            self._require_text(name, value)
        if global_hash_salt is not None:
            self._require_text("global_hash_salt", global_hash_salt)
        self._catalog = catalog
        self._aliases = alias_repository
        self._candidates = candidate_repository
        self._conflicts = conflict_repository
        self._index_projection = index_projection_service
        self._policy = policy
        self._schema_version = schema_version
        self._fingerprint_salt = fingerprint_salt
        self._template_fingerprint_salt = template_fingerprint_salt
        self._global_hash_salt = global_hash_salt
        self._global_hash_salt_version = global_hash_salt_version
        self._clock = clock or (lambda: datetime.now(UTC))

    async def list_catalog_versions(
        self, context: TrustedTenantContext
    ) -> tuple[CatalogVersionSummary, ...]:
        self._require_permission(context, MemoryPermission.READ)
        versions = await self._aliases.list_catalog_versions(
            context.tenant_id, self._schema_version
        )
        valid = tuple(item.catalog_version for item in versions if item.is_valid)
        sources = (
            await self._aliases.list_catalog_sources(
                context.tenant_id,
                self._schema_version,
                valid,
            )
            if valid
            else ()
        )
        active = next((item for item in versions if item.is_active and item.is_valid), None)
        index = (
            await self._index_projection.get_active_index_version(
                context.tenant_id,
                self._schema_version,
            )
            if self._index_projection is not None
            else None
        )
        index_version = (
            index.index_version.value
            if index is not None
            and index.is_valid
            and active
            and index.catalog_version.value == active.catalog_version
            else None
        )
        by_version: dict[str, list[FieldAlias]] = {}
        for source in sources:
            by_version.setdefault(source.alias.catalog_version.value, []).append(source.alias)

        covered = (
            {alias_signature(a) for a in by_version.get(active.catalog_version, ())}
            if active
            else set()
        )
        lineage = set(active.source_alias_ids) if active else set()
        result = []
        status: Literal[
            "invalid", "active", "historical", "empty", "included", "partial", "pending"
        ]
        for item in versions:
            aliases = by_version.get(item.catalog_version, ())
            included = sum(alias_signature(a) in covered for a in aliases)
            pending = sum(
                alias_signature(a) not in covered and a.alias_id not in lineage for a in aliases
            )
            if not item.is_valid:
                status = "invalid"
            elif item.is_active:
                status = "active"
            elif item.activated_at is not None:
                status = "historical"
            elif not aliases:
                status = "empty"
            elif included == len(aliases):
                status = "included"
            elif pending:
                status = "partial" if included else "pending"
            else:
                status = "historical"
            result.append(
                replace(
                    item,
                    publication_status=status,
                    included_alias_count=included,
                    pending_alias_count=pending if status in {"pending", "partial"} else 0,
                    active_catalog_version=active.catalog_version if active else None,
                    active_index_version=index_version,
                )
            )
        return tuple(result)

    async def get_catalog_merge(
        self,
        context: TrustedTenantContext,
        catalog_version: str,
    ) -> CatalogMergeRecord | None:
        self._require_permission(context, MemoryPermission.READ)
        return await self._aliases.get_catalog_merge(context.tenant_id, catalog_version)

    async def publication_definitions(
        self, context: TrustedTenantContext
    ) -> tuple[FieldSemanticDefinition, ...]:
        self._require_permission(context, MemoryPermission.READ)
        return await self._catalog.list_definitions(context.tenant_id)

    async def publication_sources(
        self, context: TrustedTenantContext, versions: tuple[str, ...]
    ) -> tuple[CatalogAliasSource, ...]:
        self._require_permission(context, MemoryPermission.READ)
        return await self._aliases.list_catalog_sources(
            context.tenant_id, self._schema_version, versions
        )

    async def discard_unused_catalog(
        self, context: TrustedTenantContext, catalog_version: str, reason: str
    ) -> bool:
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        reason = self._normalized("reason", reason)
        now = self._now()
        fingerprint = sha256(f"{context.tenant_id}:{catalog_version}:{reason}".encode()).hexdigest()
        audit = GovernanceAuditEvent(
            audit_id=fingerprint,
            tenant_id=context.tenant_id,
            action=GovernanceAction.DISCARD_FIELD_CATALOG,
            resource_type="field_catalog",
            resource_id=catalog_version,
            reviewer_id=context.actor_id,
            reason="unused_catalog_discard; reason_sha256=" + sha256(reason.encode()).hexdigest(),
            resource_version=catalog_version,
            trace_id=context.trace_id,
            idempotency_key_hash=fingerprint,
            created_at=now,
        )
        return await self._aliases.discard_unused_catalog(
            context.tenant_id,
            self._schema_version,
            catalog_version,
            reason,
            now,
            audit,
        )

    async def preview_catalog_merge(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
    ) -> "CatalogMergePreview":
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        if (
            not source_versions
            or len(source_versions) > 100
            or len(set(source_versions)) != len(source_versions)
        ):
            raise BadRequestError("Select 1 to 100 distinct catalog versions")
        sources = await self._aliases.list_catalog_sources(
            context.tenant_id,
            self._schema_version,
            source_versions,
        )
        if not sources:
            raise ResourceConflictError("Selected catalog versions have no approved aliases")
        effective_sources, revisions = await self._resolve_context_revisions(context, sources)
        definitions = await self._catalog.list_definitions(context.tenant_id)
        paths = {(item.document_type, item.canonical_field_path) for item in definitions}
        by_label: dict[tuple[str, str], tuple[str, bool]] = {}
        by_key: dict[
            tuple[str, str, str, bool], tuple[tuple[str, str, str, int | None, bool], ...]
        ] = {}
        conflicts: set[str] = set()
        for source in effective_sources:
            alias = source.alias
            if (alias.document_type, alias.canonical_field_path) not in paths:
                conflicts.add("schema_field_missing")
            label = (alias.document_type, alias.normalized_alias)
            mapping = (alias.canonical_field_path, alias.is_negative)
            if label in by_label and by_label[label] != mapping:
                conflicts.add("label_mapping_conflict")
            by_label[label] = mapping
            key = (
                alias.document_type,
                alias.canonical_field_path,
                alias.normalized_alias,
                alias.is_negative,
            )
            anchors = tuple(
                sorted(
                    [
                        (
                            item.normalized_text,
                            item.relation.value,
                            item.text,
                            item.max_distance,
                            item.is_negative,
                        )
                        for item in alias.context_anchors
                    ],
                    key=lambda item: (
                        item[0],
                        item[1],
                        item[2],
                        -1 if item[3] is None else item[3],
                        item[4],
                    ),
                )
            )
            if key in by_key and by_key[key] != anchors:
                conflicts.add("context_anchor_conflict")
            by_key[key] = anchors
        ordered = tuple(sorted(sources, key=lambda item: item.alias.alias_id))
        snapshot = [
            (
                item.alias.alias_id,
                item.decision_id,
                item.alias.catalog_version.value,
                item.alias.document_type,
                item.alias.canonical_field_path,
                item.alias.normalized_alias,
                item.alias.is_negative,
                [
                    (
                        anchor.normalized_text,
                        anchor.relation.value,
                        anchor.max_distance,
                        anchor.is_negative,
                    )
                    for anchor in item.alias.context_anchors
                ],
            )
            for item in ordered
        ]
        digest = sha256(
            json.dumps(
                snapshot
                if not revisions
                else {
                    "sources": snapshot,
                    "context_revisions": revisions,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return CatalogMergePreview(
            digest, ordered, len(by_key), tuple(sorted(conflicts)), effective_sources
        )

    async def _resolve_context_revisions(
        self,
        context: TrustedTenantContext,
        sources: tuple[CatalogAliasSource, ...],
    ) -> tuple[tuple[CatalogAliasSource, ...], list[JsonValue]]:
        """仅已批准且绑定原来源的修订可替代上下文；保留全部来源供清单审计。"""
        groups: dict[tuple[str, str, str, bool], list[CatalogAliasSource]] = {}
        for source in sources:
            alias = source.alias
            key = (
                alias.document_type,
                alias.canonical_field_path,
                alias.normalized_alias,
                alias.is_negative,
            )
            groups.setdefault(key, []).append(source)

        def anchors(alias: FieldAlias) -> tuple[tuple[str, str, int | None, bool], ...]:
            return tuple(
                (item.text, item.relation.value, item.max_distance, item.is_negative)
                for item in alias.context_anchors
            )

        effective, revisions = [], []
        for key, group in groups.items():
            signatures = {anchors(item.alias) for item in group}
            if len(signatures) <= 1 or key[3]:
                effective.extend(group)
                continue
            candidates = await self._candidates.list_competing(
                context.tenant_id,
                self._schema_version,
                key[0],
                key[2],
            )
            replacements = []
            provenance = None
            for candidate in candidates:
                if (
                    candidate.policy_version != CONTEXT_REVISION_POLICY
                    or candidate.status is not FieldAliasStatus.APPROVED
                    or candidate.scope is not FieldAliasCandidateScope.TENANT
                    or candidate.tenant_id != context.tenant_id
                    or candidate.schema_version != self._schema_version
                    or candidate.canonical_field_path != key[1]
                    or candidate.promoted_catalog_version is None
                ):
                    continue
                old = next(
                    (
                        item
                        for item in group
                        if self._context_revision_id(item.alias, candidate.context_anchors)
                        == candidate.candidate_id
                    ),
                    None,
                )
                new = next(
                    (
                        item
                        for item in group
                        if item.alias.catalog_version == candidate.promoted_catalog_version
                        and anchors(item.alias)
                        == tuple(
                            (a.text, a.relation.value, a.max_distance, a.is_negative)
                            for a in candidate.context_anchors
                        )
                    ),
                    None,
                )
                if old is None or new is None:
                    # 活动目录可能仅保留修订副本；历史批准来源仅用于证明，不加入候选规则。
                    if provenance is None:
                        copies = await self._aliases.list_matching_aliases(
                            context.tenant_id,
                            self._schema_version,
                            key[0],
                            key[1],
                            key[2],
                        )
                        source_versions = {
                            a.catalog_version.value for a in copies if a.eligible_for_binding
                        }
                        versions = tuple(
                            sorted(
                                c.catalog_version
                                for c in await self._aliases.list_catalog_versions(
                                    context.tenant_id,
                                    self._schema_version,
                                )
                                if c.is_valid and c.catalog_version in source_versions
                            )
                        )
                        if len(versions) > 100:
                            raise ResourceConflictError("Context revision provenance exceeds limit")
                        provenance = (
                            await self._aliases.list_catalog_sources(
                                context.tenant_id,
                                self._schema_version,
                                versions,
                            )
                            if versions
                            else ()
                        )
                        provenance = tuple(
                            item
                            for item in provenance
                            if (
                                item.alias.document_type,
                                item.alias.canonical_field_path,
                                item.alias.normalized_alias,
                                item.alias.is_negative,
                            )
                            == key
                        )
                    old = old or next(
                        (
                            item
                            for item in provenance
                            if self._context_revision_id(item.alias, candidate.context_anchors)
                            == candidate.candidate_id
                        ),
                        None,
                    )
                    new = new or next(
                        (
                            item
                            for item in provenance
                            if item.alias.catalog_version == candidate.promoted_catalog_version
                            and anchors(item.alias)
                            == tuple(
                                (a.text, a.relation.value, a.max_distance, a.is_negative)
                                for a in candidate.context_anchors
                            )
                        ),
                        None,
                    )
                if old is not None and new is not None:
                    replacements.append((candidate, old, new))
            if len(replacements) != 1:
                effective.extend(group)
                continue
            candidate, old, new = replacements[0]
            if signatures != {anchors(old.alias), anchors(new.alias)}:
                effective.extend(group)
                continue
            effective.extend(item for item in group if anchors(item.alias) == anchors(new.alias))
            revisions.append(
                {
                    "candidate_id": candidate.candidate_id,
                    "revision": candidate.revision,
                    "source_alias_id": old.alias.alias_id,
                    "replacement_alias_id": new.alias.alias_id,
                }
            )
        return tuple(sorted(effective, key=lambda item: item.alias.alias_id)), sorted(
            revisions,
            key=lambda item: str(item["candidate_id"]),
        )

    async def merge_approved_catalogs(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
        expected_digest: str,
        reason: str,
        idempotency_key: str,
    ) -> CatalogMergeRecord:
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        preview = await self.preview_catalog_merge(context, source_versions)
        if preview.digest != expected_digest:
            raise ResourceConflictError("Catalog source snapshot changed; refresh preview")
        if preview.conflicts:
            raise ResourceConflictError("Catalog sources have unresolved semantic conflicts")
        version = FieldSemanticCatalogVersion(f"tenant-merge-{preview.digest[:24]}")
        record = await self._aliases.begin_catalog_merge(
            context.tenant_id,
            self._schema_version,
            version.value,
            preview.digest,
            preview.sources,
            preview.projected_alias_count,
            context.actor_id,
            reason,
            idempotency_key,
            self._now(),
        )
        if record.status == "pending":
            await self._populate_draft_catalog(
                tenant_id=context.tenant_id,
                catalog_version=version,
                reviewer_id=context.actor_id,
                reason=reason,
                idempotency_key=idempotency_key,
                decided_at=self._now(),
                source_aliases=tuple(
                    item.alias for item in (preview.effective_sources or preview.sources)
                ),
                promoted_candidate=None,
            )
            record = await self._aliases.complete_catalog_merge(context.tenant_id, version.value)
        return record

    async def revise_approved_context(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        expected_revision: int,
        reason: str,
        idempotency_key: str,
    ) -> FieldSemanticCatalogVersion:
        """执行已授权上下文修订；旧候选、别名及审核事实不改写。"""
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        candidate = await self._require_tenant_candidate(context.tenant_id, candidate_id)
        self._require_current_revision(candidate, expected_revision)
        if (
            candidate.status is not FieldAliasStatus.APPROVED
            or candidate.canonical_field_path != "is_seal"
            or normalize_field_label(candidate.alias_text).rstrip(":：")
            != normalize_field_label("DN/CN标识")
        ):
            raise ResourceConflictError("Approved DN/CN revision source required")
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        digest = self._tenant_digest(
            context.tenant_id,
            "approved-context-revision-v2",
            {
                "candidate": candidate_id,
                "revision": expected_revision,
                "remove_anchor": "following:否",
                "idempotency_key": idempotency_key,
            },
        )
        version = FieldSemanticCatalogVersion(f"tenant-revision-{digest[:24]}")
        existing = await self._aliases.get_catalog_merge(context.tenant_id, version.value)
        if existing is not None and existing.status == "ready":
            return version
        definitions = await self._catalog.list_definitions(context.tenant_id)
        originals = tuple(a for d in definitions for a in (*d.aliases, *d.negative_aliases))
        targets = tuple(
            a
            for a in originals
            if a.canonical_field_path == "is_seal"
            and a.normalized_alias == candidate.normalized_alias
            and not a.is_negative
        )
        if len(targets) != 1 or not targets[0].eligible_for_binding:
            raise ResourceConflictError("DN/CN revision source is ambiguous")
        target = targets[0]
        if not any(
            a.text == "否" and a.relation.value == "following" for a in target.context_anchors
        ):
            raise ResourceConflictError("Expected historical value anchor not found")
        now = self._now()
        sources = await self._aliases.list_catalog_sources(
            context.tenant_id,
            self._schema_version,
            tuple(sorted({a.catalog_version.value for a in originals})),
        )
        await self._aliases.begin_catalog_merge(
            context.tenant_id,
            self._schema_version,
            version.value,
            digest,
            sources,
            len(originals),
            context.actor_id,
            reason,
            idempotency_key,
            now,
        )
        revised = tuple(
            replace(
                a,
                context_anchors=tuple(
                    anchor
                    for anchor in a.context_anchors
                    if not (
                        anchor.text == "否"
                        and anchor.relation.value == "following"
                        and not anchor.is_negative
                    )
                ),
            )
            if a.alias_id == target.alias_id
            else a
            for a in originals
        )
        await self._populate_draft_catalog(
            tenant_id=context.tenant_id,
            catalog_version=version,
            reviewer_id=context.actor_id,
            reason=f"{reason}; supersedes={target.alias_id}; source_revision={expected_revision}",
            idempotency_key=idempotency_key,
            decided_at=now,
            source_aliases=revised,
            promoted_candidate=None,
        )
        await self._aliases.complete_catalog_merge(context.tenant_id, version.value)
        return version

    async def stage_schema_alias(
        self,
        context: TrustedTenantContext,
        source_alias_id: str,
    ) -> FieldAliasCandidate:
        """旧批准标签只产生新版待治理候选，不复制批准或伪造映射。"""
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        source = await self._aliases.get_alias(context.tenant_id, source_alias_id)
        if (
            source is None
            or source.schema_version != "4.0.0"
            or not source.eligible_for_binding
            or self._schema_version != "5.0.0"
            or source.canonical_field_path in {"invoice_date", "bookkeeping_datetime"}
        ):
            raise ResourceConflictError("Schema alias source is not compatible")
        definitions = await self._catalog.list_definitions(context.tenant_id)
        if not any(d.canonical_field_path == source.canonical_field_path for d in definitions):
            raise ResourceConflictError("Schema alias field is missing")
        identity = self._tenant_digest(
            context.tenant_id,
            "field-alias-candidate",
            {
                "policy_version": self._policy.version,
                "schema_version": self._schema_version,
                "document_type": source.document_type,
                "canonical_field_path": source.canonical_field_path,
                "normalized_alias": source.normalized_alias,
            },
        )
        existing = await self._candidates.get(context.tenant_id, identity)
        if existing is not None:
            return existing
        now = self._now()
        candidate = FieldAliasCandidate(
            candidate_id=identity,
            scope=FieldAliasCandidateScope.TENANT,
            tenant_id=context.tenant_id,
            schema_version=self._schema_version,
            document_type=source.document_type,
            canonical_field_path=source.canonical_field_path,
            alias_text=source.alias_text,
            normalized_alias=source.normalized_alias,
            policy_version=self._policy.version,
            context_anchors=source.context_anchors,
            status=FieldAliasStatus.PENDING,
            canonical_collision=any(
                source.normalized_alias
                in self._canonical_labels(d.canonical_field_path, d.display_name)
                for d in definitions
            ),
            support_window_days=self._policy.support_window_days,
            revision=1,
            submitted_at=now,
            updated_at=now,
        )
        # 不创建人工支持事件；单独治理决定才能赋予标签资格。
        return await self._candidates.save_schema_proposal(candidate, source_alias_id)

    def _context_revision_id(
        self, source: FieldAlias, anchors: tuple[FieldContextAnchor, ...]
    ) -> str:
        def signature(items: tuple[FieldContextAnchor, ...]) -> list[JsonValue]:
            return [
                {
                    "text": item.text,
                    "relation": item.relation.value,
                    "max_distance": item.max_distance,
                    "negative": item.is_negative,
                }
                for item in items
            ]

        return self._tenant_digest(
            source.tenant_id,
            CONTEXT_REVISION_POLICY,
            {
                "source_alias_id": source.alias_id,
                "source_catalog": source.catalog_version.value,
                "source_anchors": signature(source.context_anchors),
                "replacement": signature(anchors),
            },
        )

    async def stage_context_revision(
        self,
        context: TrustedTenantContext,
        source_alias_id: str,
        evidence: FieldBindingEvidence,
    ) -> FieldAliasCandidate:
        """受控保存证据仅产生pending修订，不继承旧批准或制造客户映射。"""
        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        definitions = await self._catalog.list_definitions(context.tenant_id)
        source = next(
            (
                alias
                for definition in definitions
                for alias in definition.aliases
                if alias.alias_id == source_alias_id and alias.eligible_for_binding
            ),
            None,
        )
        decision = evidence.binding_decision
        if (
            source is None
            or source.schema_version != self._schema_version
            or source.is_negative
            or decision is None
            or decision.status.value != "accepted"
            or decision.selected_canonical_field_path != source.canonical_field_path
            or decision.catalog_version != source.catalog_version
            or evidence.normalized_label != source.normalized_alias
            or not evidence.association_verified
            or not evidence.current_value_unique
            or not evidence.document_id
            or evidence.role_conflicts
        ):
            raise ResourceConflictError("Context revision requires a complete current source")
        anchors = self._candidate_anchors("context-proposal", evidence)
        if tuple((a.text, a.relation, a.max_distance, a.is_negative) for a in anchors) == tuple(
            (a.text, a.relation, a.max_distance, a.is_negative) for a in source.context_anchors
        ):
            raise ResourceConflictError("Context revision has no change")
        identity = self._context_revision_id(source, anchors)
        existing = await self._candidates.get(context.tenant_id, identity)
        if existing is not None:
            return existing
        now = self._now()
        candidate = FieldAliasCandidate(
            candidate_id=identity,
            scope=FieldAliasCandidateScope.TENANT,
            tenant_id=context.tenant_id,
            schema_version=self._schema_version,
            document_type=source.document_type,
            canonical_field_path=source.canonical_field_path,
            alias_text=source.alias_text,
            normalized_alias=source.normalized_alias,
            policy_version=CONTEXT_REVISION_POLICY,
            context_anchors=self._candidate_anchors(identity, evidence),
            status=FieldAliasStatus.PENDING,
            canonical_collision=any(
                source.normalized_alias
                in self._canonical_labels(definition.canonical_field_path, definition.display_name)
                for definition in definitions
            ),
            support_window_days=self._policy.support_window_days,
            revision=1,
            submitted_at=now,
            updated_at=now,
        )
        return await self._candidates.save_context_proposal(candidate, source.alias_id)

    async def record_human_mapping(
        self,
        *,
        tenant_id: str,
        identity: WorkflowIdentity,
        reviewer_id: str,
        evidence: FieldBindingEvidence,
        binding_decision_id: str,
        document_type: str,
        canonical_field_path: str,
        catalog_version: FieldSemanticCatalogVersion,
        reason: str,
        template_features: Mapping[str, JsonValue],
        skip_canonical_label: bool = False,
    ) -> FieldAliasLearningResult | None:
        """标准名称不生成别名；其他来源事实聚合为待治理候选。"""

        for name, value in (
            ("tenant_id", tenant_id),
            ("reviewer_id", reviewer_id),
            ("binding_decision_id", binding_decision_id),
            ("document_type", document_type),
            ("canonical_field_path", canonical_field_path),
            ("reason", reason),
        ):
            self._require_text(name, value)
        if evidence.document_id != identity.document_id:
            raise BadRequestError("Field binding evidence belongs to another document")
        normalized_alias = normalize_field_label(evidence.observed_label)
        if not normalized_alias or normalized_alias != evidence.normalized_label:
            raise BadRequestError("Field alias label is not canonically normalized")

        definitions = await self._catalog.list_definitions(
            tenant_id,
            document_type=document_type,
            catalog_version=catalog_version,
        )
        if not any(
            item.is_valid and item.canonical_field_path == canonical_field_path
            for item in definitions
        ):
            raise BadRequestError("Field alias target is absent from the current Schema")
        canonical_collision = any(
            normalized_alias in self._canonical_labels(item.canonical_field_path, item.display_name)
            for item in definitions
        )
        if skip_canonical_label and canonical_collision:
            raise ResourceConflictError("Alias is already a canonical field label")
        if any(
            item.canonical_field_path == canonical_field_path
            and normalized_alias
            in self._canonical_labels(item.canonical_field_path, item.display_name)
            for item in definitions
        ):
            return None
        candidate_id = self._tenant_digest(
            tenant_id,
            "field-alias-candidate",
            {
                "policy_version": self._policy.version,
                "schema_version": definitions[0].schema_version,
                "document_type": document_type,
                "canonical_field_path": canonical_field_path,
                "normalized_alias": normalized_alias,
            },
        )
        anchors = self._candidate_anchors(candidate_id, evidence)
        if not anchors and evidence.observed_label.strip() in {"名称", "其他", "小写", "大写"}:
            raise ResourceConflictError("Ambiguous alias requires verified structural context")
        now = self._now()
        candidate = FieldAliasCandidate(
            candidate_id=candidate_id,
            scope=FieldAliasCandidateScope.TENANT,
            tenant_id=tenant_id,
            schema_version=definitions[0].schema_version,
            document_type=document_type,
            canonical_field_path=canonical_field_path,
            alias_text=evidence.observed_label,
            normalized_alias=normalized_alias,
            policy_version=self._policy.version,
            context_anchors=anchors,
            status=FieldAliasStatus.PENDING,
            canonical_collision=canonical_collision,
            support_window_days=self._policy.support_window_days,
            revision=1,
            submitted_at=now,
            updated_at=now,
        )
        existing = await self._candidates.get(tenant_id, candidate_id)
        competing = await self._candidates.list_competing(
            tenant_id,
            definitions[0].schema_version,
            document_type,
            normalized_alias,
        )
        if any(
            item.candidate_id != candidate_id and item.canonical_field_path == canonical_field_path
            for item in competing
        ):
            raise ResourceConflictError("Alias already has a governance candidate")
        if existing is not None and existing.status in {
            FieldAliasStatus.REJECTED,
            FieldAliasStatus.SUSPENDED,
            FieldAliasStatus.INVALIDATED,
        }:
            raise ResourceConflictError("Alias is rejected, locked, or deleted")
        if existing is None and any(
            item.canonical_field_path == canonical_field_path
            and any(alias.normalized_alias == normalized_alias for alias in item.aliases)
            for item in definitions
        ):
            raise ResourceConflictError("Alias already exists in the current field catalog")
        support_id = self._tenant_digest(
            tenant_id,
            "field-alias-support",
            {
                "run_id": identity.run_id,
                "document_id": identity.document_id,
                "evidence_id": evidence.evidence_id,
                "binding_decision_id": binding_decision_id,
            },
        )
        support = FieldAliasCandidateSupport(
            support_id=support_id,
            candidate_id=candidate_id,
            tenant_id=tenant_id,
            document_id=identity.document_id,
            run_id=identity.run_id,
            evidence_id=evidence.evidence_id,
            binding_decision_id=binding_decision_id,
            reviewer_id=reviewer_id,
            source_catalog_version=catalog_version,
            reason=reason,
            template_fingerprint=self._template_fingerprint(
                tenant_id,
                template_features,
            ),
            occurred_at=now,
        )
        persisted = await self._candidates.save_pending(candidate, support)
        competing = await self._candidates.list_competing(
            tenant_id,
            persisted.schema_version,
            persisted.document_type,
            persisted.normalized_alias,
        )
        candidate_conflict = await self._record_competing_conflict(persisted, competing)
        catalog_conflict = await self._record_catalog_alias_conflict(
            persisted,
            definitions,
        )
        summary = await self._candidates.summarize_support(
            tenant_id,
            persisted.candidate_id,
            now,
        )
        return FieldAliasLearningResult(
            candidate=persisted,
            support=support,
            support_summary=summary,
            conflict_ids=tuple(
                dict.fromkeys(
                    conflict.conflict_id
                    for conflict in (candidate_conflict, catalog_conflict)
                    if conflict is not None
                )
            ),
        )

    async def approve_tenant_candidate(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        reason: str,
        idempotency_key: str,
        expected_revision: int,
        audit_event: GovernanceAuditEvent | None = None,
    ) -> FieldAliasPromotion:
        """Promote one eligible tenant candidate into a new inactive Catalog version."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        candidate_id = self._normalized("candidate_id", candidate_id)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        self._require_expected_revision(expected_revision)
        replay = await self._replay_candidate_decision(
            tenant_id=context.tenant_id,
            candidate_id=candidate_id,
            status=FieldAliasStatus.APPROVED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )
        if replay is not None:
            if replay.promoted_catalog_version is None:
                raise ResourceConflictError("Approved alias replay has no Catalog version")
            support = await self._candidates.summarize_support(
                context.tenant_id,
                candidate_id,
                self._now(),
            )
            return FieldAliasPromotion(
                replay,
                replay.promoted_catalog_version,
                support,
            )
        candidate = await self._require_tenant_candidate(context.tenant_id, candidate_id)
        self._require_current_revision(candidate, expected_revision)
        now = self._now()
        support = await self._candidates.summarize_support(
            context.tenant_id,
            candidate_id,
            now,
        )
        if candidate.status not in {FieldAliasStatus.PENDING, FieldAliasStatus.SUSPENDED}:
            raise ResourceConflictError("Alias candidate is not eligible for approval")
        competing = await self._candidates.list_competing(
            context.tenant_id,
            candidate.schema_version,
            candidate.document_type,
            candidate.normalized_alias,
        )
        context_revision = candidate.policy_version == CONTEXT_REVISION_POLICY
        if any(
            item.candidate_id != candidate_id
            and item.canonical_field_path == candidate.canonical_field_path
            and not (context_revision and item.status is FieldAliasStatus.APPROVED)
            for item in competing
        ):
            raise ResourceConflictError("Alias already has a governance candidate")
        if candidate.schema_version != self._schema_version:
            raise ResourceConflictError(
                "Alias candidate belongs to a different Entity Schema version"
            )
        if candidate.canonical_collision:
            raise ResourceConflictError(
                "Alias collides with a canonical field label and cannot be promoted"
            )
        open_conflicts = await self._conflicts.list_open_for_alias_candidate(
            context.tenant_id,
            candidate_id,
        )
        if open_conflicts:
            raise ResourceConflictError("Alias candidate has unresolved competing field mappings")

        source_definitions = await self._catalog.list_definitions(context.tenant_id)
        if not source_definitions:
            raise ResourceConflictError("Current field semantic catalog is empty")
        if not context_revision and any(
            item.canonical_field_path == candidate.canonical_field_path
            and any(alias.normalized_alias == candidate.normalized_alias for alias in item.aliases)
            for item in source_definitions
        ):
            raise ResourceConflictError("Alias already exists in the current field catalog")
        if context_revision and not any(
            alias.eligible_for_binding
            and not alias.is_negative
            and alias.canonical_field_path == candidate.canonical_field_path
            and alias.normalized_alias == candidate.normalized_alias
            and self._context_revision_id(alias, candidate.context_anchors)
            == candidate.candidate_id
            for definition in source_definitions
            for alias in definition.aliases
        ):
            raise ResourceConflictError("Context revision approved source changed")
        source_versions = {item.catalog_version for item in source_definitions}
        if len(source_versions) != 1:
            raise ResourceConflictError("Current field semantic catalog has mixed versions")
        catalog_conflict = await self._record_catalog_alias_conflict(
            candidate,
            source_definitions,
        )
        if catalog_conflict is not None:
            raise ResourceConflictError("Alias conflicts with an approved Catalog mapping")
        draft_version = FieldSemanticCatalogVersion(
            f"tenant-alias-{candidate.candidate_id[:20]}-r{expected_revision + 1}"
        )
        await self._catalog.register_catalog_version(
            context.tenant_id,
            draft_version,
            context.actor_id,
            now,
        )
        source_aliases = tuple(
            alias
            for definition in source_definitions
            for alias in (*definition.aliases, *definition.negative_aliases)
        )
        await self._populate_draft_catalog(
            tenant_id=context.tenant_id,
            catalog_version=draft_version,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=now,
            source_aliases=source_aliases,
            promoted_candidate=candidate,
        )
        decision = self._candidate_decision(
            candidate=candidate,
            status=FieldAliasStatus.APPROVED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=now,
            promoted_catalog_version=draft_version,
        )
        approved = await self._candidates.decide(
            decision,
            tenant_id=context.tenant_id,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )
        return FieldAliasPromotion(approved, draft_version, support)

    async def reject_tenant_candidate(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        reason: str,
        idempotency_key: str,
        expected_revision: int,
        audit_event: GovernanceAuditEvent | None = None,
    ) -> FieldAliasCandidate:
        """Reject a pending candidate and resolve its competing-mapping conflicts."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        candidate_id = self._normalized("candidate_id", candidate_id)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        self._require_expected_revision(expected_revision)
        replay = await self._replay_candidate_decision(
            tenant_id=context.tenant_id,
            candidate_id=candidate_id,
            status=FieldAliasStatus.REJECTED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )
        if replay is None:
            candidate = await self._require_tenant_candidate(context.tenant_id, candidate_id)
            self._require_current_revision(candidate, expected_revision)
            if candidate.status is not FieldAliasStatus.PENDING:
                raise ResourceConflictError("Only pending alias candidates may be rejected")
            now = self._now()
            decision = self._candidate_decision(
                candidate=candidate,
                status=FieldAliasStatus.REJECTED,
                authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
                reviewer_id=context.actor_id,
                reason=reason,
                idempotency_key=idempotency_key,
                decided_at=now,
            )
            rejected = await self._candidates.decide(
                decision,
                tenant_id=context.tenant_id,
                expected_revision=expected_revision,
                audit_event=audit_event,
            )
        else:
            candidate = replay
            rejected = replay
            previous_decision = await self._candidates.get_decision_by_idempotency_hash(
                context.tenant_id,
                candidate_id,
                self._digest_text(idempotency_key),
            )
            if previous_decision is None:
                raise ResourceConflictError("Rejected alias decision is unavailable")
            decision = previous_decision
            now = decision.decided_at
        conflicts = await self._conflicts.list_open_for_alias_candidate(
            context.tenant_id,
            candidate.candidate_id,
        )
        for conflict in conflicts:
            await self._conflicts.resolve(
                context.tenant_id,
                conflict.conflict_id,
                MemoryConflictStatus.RESOLVED,
                decision.decision_id,
                now,
            )
        remaining = await self._candidates.list_competing(
            context.tenant_id,
            candidate.schema_version,
            candidate.document_type,
            candidate.normalized_alias,
        )
        if remaining:
            await self._record_competing_conflict(remaining[0], remaining)
        return rejected

    async def disable_tenant_alias(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        reason: str,
        idempotency_key: str,
        expected_revision: int,
        audit_event: GovernanceAuditEvent | None = None,
    ) -> FieldAliasCandidate:
        """Suspend a promoted alias and invalidate every derived index of its Catalog."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        candidate = await self._require_tenant_candidate(
            context.tenant_id,
            self._normalized("candidate_id", candidate_id),
        )
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        self._require_expected_revision(expected_revision)
        replay = await self._replay_candidate_decision(
            tenant_id=context.tenant_id,
            candidate_id=candidate.candidate_id,
            status=FieldAliasStatus.SUSPENDED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )
        if replay is not None:
            return replay
        self._require_current_revision(candidate, expected_revision)
        if (
            candidate.status is not FieldAliasStatus.APPROVED
            or candidate.promoted_catalog_version is None
        ):
            raise ResourceConflictError("Only promoted aliases may be suspended")
        now = self._now()
        aliases = await self._aliases.list_matching_aliases(
            context.tenant_id,
            candidate.schema_version,
            candidate.document_type,
            candidate.canonical_field_path,
            candidate.normalized_alias,
        )
        if not any(
            alias.status in {FieldAliasStatus.APPROVED, FieldAliasStatus.SUSPENDED}
            for alias in aliases
        ):
            raise ResourceConflictError("Promoted alias is absent from its Catalog")
        for alias in aliases:
            if alias.status is FieldAliasStatus.APPROVED:
                await self._catalog.decide_alias(
                    context.tenant_id,
                    alias.alias_id,
                    FieldAliasStatus.SUSPENDED,
                    context.actor_id,
                    reason,
                    f"{idempotency_key}:alias:{alias.alias_id}",
                    now,
                )
        if self._index_projection is not None:
            for version in {alias.catalog_version for alias in aliases}:
                await self._index_projection.invalidate_catalog(
                    context.tenant_id,
                    candidate.schema_version,
                    version,
                    reason,
                )
        decision = self._candidate_decision(
            candidate=candidate,
            status=FieldAliasStatus.SUSPENDED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=now,
        )
        return await self._candidates.decide(
            decision,
            tenant_id=context.tenant_id,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )

    async def delete_tenant_alias(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        reason: str,
        idempotency_key: str,
        expected_revision: int,
        audit_event: GovernanceAuditEvent | None = None,
    ) -> FieldAliasCandidate:
        """Revoke every catalog copy while retaining source facts and audit history."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        candidate_id = self._normalized("candidate_id", candidate_id)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        self._require_expected_revision(expected_revision)
        replay = await self._replay_candidate_decision(
            tenant_id=context.tenant_id,
            candidate_id=candidate_id,
            status=FieldAliasStatus.INVALIDATED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )
        if replay is not None:
            return replay
        candidate = await self._require_tenant_candidate(context.tenant_id, candidate_id)
        self._require_current_revision(candidate, expected_revision)
        if candidate.status not in {
            FieldAliasStatus.PENDING,
            FieldAliasStatus.APPROVED,
            FieldAliasStatus.SUSPENDED,
        }:
            raise ResourceConflictError("Only pending or promoted aliases may be deleted")
        now = self._now()
        aliases = (
            await self._aliases.list_matching_aliases(
                context.tenant_id,
                candidate.schema_version,
                candidate.document_type,
                candidate.canonical_field_path,
                candidate.normalized_alias,
            )
            if candidate.promoted_catalog_version is not None
            else ()
        )
        for alias in aliases:
            if alias.status is not FieldAliasStatus.INVALIDATED:
                await self._catalog.decide_alias(
                    context.tenant_id,
                    alias.alias_id,
                    FieldAliasStatus.INVALIDATED,
                    context.actor_id,
                    reason,
                    f"{idempotency_key}:alias:{alias.alias_id}",
                    now,
                )
        if self._index_projection is not None:
            for version in {alias.catalog_version for alias in aliases}:
                await self._index_projection.invalidate_catalog(
                    context.tenant_id,
                    candidate.schema_version,
                    version,
                    reason,
                )
        decision = self._candidate_decision(
            candidate=candidate,
            status=FieldAliasStatus.INVALIDATED,
            authority=FieldAliasCandidateDecisionAuthority.TENANT_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=now,
        )
        return await self._candidates.decide(
            decision,
            tenant_id=context.tenant_id,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )

    async def govern_catalog_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        idempotency_key: str,
        target_status: FieldAliasStatus,
    ) -> FieldAlias:
        """Revoke a legacy catalog alias that has no candidate aggregate."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        alias_id = self._normalized("alias_id", alias_id)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        if target_status not in {FieldAliasStatus.SUSPENDED, FieldAliasStatus.INVALIDATED}:
            raise BadRequestError("Unsupported catalog alias action")
        selected = await self._aliases.get_alias(context.tenant_id, alias_id)
        if selected is None:
            raise ResourceNotFoundError("Field alias was not found")
        allowed = (
            {FieldAliasStatus.APPROVED}
            if target_status is FieldAliasStatus.SUSPENDED
            else {FieldAliasStatus.APPROVED, FieldAliasStatus.SUSPENDED}
        )
        resuming = (
            selected.status is target_status
            and selected.reviewed_by == context.actor_id
            and selected.review_reason == reason
        )
        if (selected.status not in allowed and not resuming) or (
            not selected.is_valid and not resuming
        ):
            raise ResourceConflictError("Field alias is not available for this action")
        competing = await self._candidates.list_competing(
            context.tenant_id,
            selected.schema_version,
            selected.document_type,
            selected.normalized_alias,
        )
        if any(item.canonical_field_path == selected.canonical_field_path for item in competing):
            raise ResourceConflictError("Govern this alias through its candidate record")
        copies = await self._aliases.list_matching_aliases(
            context.tenant_id,
            selected.schema_version,
            selected.document_type,
            selected.canonical_field_path,
            selected.normalized_alias,
        )
        now = self._now()
        for alias in copies:
            if alias.status in allowed:
                await self._catalog.decide_alias(
                    context.tenant_id,
                    alias.alias_id,
                    target_status,
                    context.actor_id,
                    reason,
                    f"{idempotency_key}:alias:{alias.alias_id}",
                    now,
                )
        if self._index_projection is not None:
            for version in {alias.catalog_version for alias in copies}:
                await self._index_projection.invalidate_catalog(
                    context.tenant_id,
                    selected.schema_version,
                    version,
                    reason,
                )
        updated = await self._aliases.get_alias(context.tenant_id, alias_id)
        if updated is None:
            raise ResourceNotFoundError("Field alias was not found")
        return updated

    async def invalidate_catalog_version(
        self,
        context: TrustedTenantContext,
        catalog_version: FieldSemanticCatalogVersion,
        reason: str,
    ) -> bool:
        """Invalidate PostgreSQL catalog state before deleting rebuildable projections."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        reason = self._normalized("reason", reason)
        now = self._now()
        changed = await self._aliases.invalidate_catalog_version(
            context.tenant_id,
            self._schema_version_for_catalog(context.tenant_id, catalog_version),
            catalog_version,
            reason,
            now,
        )
        if self._index_projection is not None:
            await self._index_projection.invalidate_catalog(
                context.tenant_id,
                self._schema_version_for_catalog(context.tenant_id, catalog_version),
                catalog_version,
                reason,
            )
        return changed

    async def reissue_catalog_version(
        self,
        context: TrustedTenantContext,
        source_catalog_version: FieldSemanticCatalogVersion,
        reason: str,
        idempotency_key: str,
    ) -> FieldSemanticCatalogVersion:
        """Clone a valid historical Catalog into an inactive rollback candidate."""

        self._require_permission(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        schema_version = self._schema_version_for_catalog(
            context.tenant_id,
            source_catalog_version,
        )
        if not await self._aliases.is_catalog_version_published(
            context.tenant_id,
            schema_version,
            source_catalog_version,
        ):
            raise ResourceConflictError("Only a valid persisted Catalog may be reissued")
        source_aliases = await self._aliases.list_approved_aliases(
            context.tenant_id,
            schema_version,
            source_catalog_version,
        )
        idempotency_hash = self._digest_text(idempotency_key)
        draft_version = FieldSemanticCatalogVersion(
            f"catalog-reissue-{source_catalog_version.value[:48]}-{idempotency_hash[:12]}"
        )
        now = self._now()
        await self._catalog.register_catalog_version(
            context.tenant_id,
            draft_version,
            context.actor_id,
            now,
        )
        await self._populate_draft_catalog(
            tenant_id=context.tenant_id,
            catalog_version=draft_version,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=now,
            source_aliases=source_aliases,
            promoted_candidate=None,
        )
        return draft_version

    async def propose_global_candidate(
        self,
        context: TrustedTenantContext,
        source_candidate_ids: Sequence[str],
    ) -> FieldAliasCandidate:
        """Create a pending global proposal from irreversible cross-tenant aggregates."""

        self._require_permission(context, MemoryPermission.GOVERN_GLOBAL_FIELD_ALIAS)
        if self._global_hash_salt is None:
            raise ServiceUnavailableError("Global field alias hashing is not configured")
        candidate_ids = tuple(dict.fromkeys(source_candidate_ids))
        if len(candidate_ids) < self._policy.global_min_distinct_tenants:
            raise BadRequestError("Insufficient tenant candidates for a global proposal")
        sources = await self._candidates.list_by_ids_unscoped(candidate_ids)
        if len(sources) != len(candidate_ids):
            raise ResourceNotFoundError("A global alias source candidate was not found")
        if any(
            item.scope is not FieldAliasCandidateScope.TENANT
            or item.status is not FieldAliasStatus.APPROVED
            or item.tenant_id is None
            or item.promoted_catalog_version is None
            or item.canonical_collision
            for item in sources
        ):
            raise ResourceConflictError(
                "Global proposals require approved, non-colliding tenant candidates"
            )
        published_sources = tuple(
            [
                await self._aliases.is_catalog_version_published(
                    source.tenant_id,
                    source.schema_version,
                    source.promoted_catalog_version,
                )
                for source in sources
                if source.tenant_id is not None and source.promoted_catalog_version is not None
            ]
        )
        if len(published_sources) != len(sources) or not all(published_sources):
            raise ResourceConflictError(
                "Global proposal sources must belong to published, valid Catalogs"
            )
        tenant_ids = tuple(item.tenant_id for item in sources if item.tenant_id is not None)
        if len(set(tenant_ids)) < self._policy.global_min_distinct_tenants:
            raise ResourceConflictError("Global proposal sources lack tenant diversity")
        semantic_keys = {
            (
                item.schema_version,
                item.document_type,
                item.canonical_field_path,
                item.normalized_alias,
            )
            for item in sources
        }
        if len(semantic_keys) != 1:
            raise ResourceConflictError("Global alias sources disagree on label or canonical field")
        schema_version, document_type, field_path, normalized_alias = next(iter(semantic_keys))
        now = self._now()
        summaries = tuple(
            [
                await self._candidates.summarize_support(
                    source.tenant_id or "",
                    source.candidate_id,
                    now,
                )
                for source in sources
            ]
        )
        tenant_fingerprints = tuple(
            sorted(
                self._global_digest("tenant", {"tenant_id": tenant_id})
                for tenant_id in set(tenant_ids)
            )
        )
        aggregate_counts = {
            "source_count": sum(item.source_count for item in summaries),
            "distinct_documents": sum(item.distinct_documents for item in summaries),
            "distinct_templates": sum(item.distinct_templates for item in summaries),
            "distinct_reviewers": sum(item.distinct_reviewers for item in summaries),
        }
        global_id = self._global_digest(
            "field-alias-global-candidate",
            {
                "policy_version": self._policy.version,
                "schema_version": schema_version,
                "document_type": document_type,
                "canonical_field_path": field_path,
                "normalized_alias": normalized_alias,
                "tenant_fingerprints": tenant_fingerprints,
                **aggregate_counts,
            },
        )
        snapshot = GlobalFieldAliasSupportSnapshot(
            candidate_id=global_id,
            salt_version=self._global_hash_salt_version,
            tenant_fingerprints=tenant_fingerprints,
            source_count=aggregate_counts["source_count"],
            distinct_documents=aggregate_counts["distinct_documents"],
            distinct_templates=aggregate_counts["distinct_templates"],
            distinct_reviewers=aggregate_counts["distinct_reviewers"],
            created_at=now,
        )
        candidate = FieldAliasCandidate(
            candidate_id=global_id,
            scope=FieldAliasCandidateScope.GLOBAL,
            tenant_id=None,
            schema_version=schema_version,
            document_type=document_type,
            canonical_field_path=field_path,
            alias_text=normalized_alias,
            normalized_alias=normalized_alias,
            policy_version=self._policy.version,
            context_anchors=(),
            status=FieldAliasStatus.PENDING,
            canonical_collision=False,
            support_window_days=self._policy.support_window_days,
            revision=1,
            submitted_at=now,
            updated_at=now,
        )
        return await self._candidates.save_pending(candidate, None, snapshot)

    async def approve_global_candidate(
        self,
        context: TrustedTenantContext,
        candidate_id: str,
        reason: str,
        idempotency_key: str,
    ) -> FieldAliasCandidate:
        """Approve global governance metadata without injecting any tenant index."""

        self._require_permission(context, MemoryPermission.GOVERN_GLOBAL_FIELD_ALIAS)
        candidate_id = self._normalized("candidate_id", candidate_id)
        reason = self._normalized("reason", reason)
        idempotency_key = self._normalized("idempotency_key", idempotency_key)
        candidate = await self._candidates.get_global(candidate_id)
        if candidate is None:
            raise ResourceNotFoundError("Global alias candidate was not found")
        if candidate.status is FieldAliasStatus.APPROVED:
            return candidate
        if candidate.status is not FieldAliasStatus.PENDING:
            raise ResourceConflictError("Global alias candidate is not approvable")
        support = await self._candidates.get_global_support(candidate_id)
        if (
            support is None
            or len(support.tenant_fingerprints) < self._policy.global_min_distinct_tenants
        ):
            raise ResourceConflictError("Global alias candidate lacks tenant diversity")
        decision = self._candidate_decision(
            candidate=candidate,
            status=FieldAliasStatus.APPROVED,
            authority=FieldAliasCandidateDecisionAuthority.GLOBAL_GOVERNOR,
            reviewer_id=context.actor_id,
            reason=reason,
            idempotency_key=idempotency_key,
            decided_at=self._now(),
        )
        return await self._candidates.decide(
            decision,
            tenant_id=None,
            expected_revision=candidate.revision,
        )

    async def _record_competing_conflict(
        self,
        candidate: FieldAliasCandidate,
        competing: Sequence[FieldAliasCandidate],
    ) -> MemoryConflictRecord | None:
        conflicting = tuple(
            item
            for item in competing
            if item.canonical_field_path != candidate.canonical_field_path
        )
        if not conflicting or candidate.tenant_id is None:
            return None
        candidates = tuple(
            sorted(
                {candidate, *conflicting},
                key=lambda item: item.candidate_id,
            )
        )
        candidate_ids = tuple(item.candidate_id for item in candidates)
        candidate_paths = tuple(sorted({item.canonical_field_path for item in candidates}))
        fingerprint = self._tenant_digest(
            candidate.tenant_id,
            "field-alias-conflict",
            {
                "schema_version": candidate.schema_version,
                "document_type": candidate.document_type,
                "normalized_alias": candidate.normalized_alias,
                "candidate_ids": candidate_ids,
                "candidate_field_paths": candidate_paths,
            },
        )
        conflict = MemoryConflictRecord(
            conflict_id=self._digest_text(f"field-alias-conflict\0{fingerprint}"),
            tenant_id=candidate.tenant_id,
            example_ids=(),
            document_type=candidate.document_type,
            field_path=candidate.normalized_alias,
            schema_version=candidate.schema_version,
            conflict_type="field_alias_competing_binding",
            fingerprint=fingerprint,
            reason_codes=("field_alias.same_label_multiple_fields",),
            evidence_references=tuple(f"field-alias-candidate:{item}" for item in candidate_ids),
            status=MemoryConflictStatus.OPEN,
            detected_at=max(item.submitted_at for item in candidates),
            resolved_at=None,
            resolution_decision_id=None,
            field_alias_candidate_ids=candidate_ids,
            candidate_field_paths=candidate_paths,
        )
        return await self._conflicts.save(conflict)

    async def _record_catalog_alias_conflict(
        self,
        candidate: FieldAliasCandidate,
        definitions: Sequence[FieldSemanticDefinition],
    ) -> MemoryConflictRecord | None:
        if candidate.tenant_id is None:
            return None
        conflicting_aliases = tuple(
            sorted(
                (
                    definition.canonical_field_path,
                    alias.alias_id,
                )
                for definition in definitions
                if definition.canonical_field_path != candidate.canonical_field_path
                for alias in definition.aliases
                if alias.normalized_alias == candidate.normalized_alias
            )
        )
        if not conflicting_aliases:
            return None
        candidate_paths = tuple(
            sorted(
                {
                    candidate.canonical_field_path,
                    *(field_path for field_path, _ in conflicting_aliases),
                }
            )
        )
        alias_ids = tuple(alias_id for _, alias_id in conflicting_aliases)
        fingerprint = self._tenant_digest(
            candidate.tenant_id,
            "field-alias-catalog-conflict",
            {
                "schema_version": candidate.schema_version,
                "document_type": candidate.document_type,
                "normalized_alias": candidate.normalized_alias,
                "candidate_id": candidate.candidate_id,
                "catalog_alias_ids": alias_ids,
                "candidate_field_paths": candidate_paths,
            },
        )
        return await self._conflicts.save(
            MemoryConflictRecord(
                conflict_id=self._digest_text(f"field-alias-catalog-conflict\0{fingerprint}"),
                tenant_id=candidate.tenant_id,
                example_ids=(),
                document_type=candidate.document_type,
                field_path=candidate.normalized_alias,
                schema_version=candidate.schema_version,
                conflict_type="field_alias_catalog_competing_binding",
                fingerprint=fingerprint,
                reason_codes=("field_alias.catalog_label_multiple_fields",),
                evidence_references=(
                    f"field-alias-candidate:{candidate.candidate_id}",
                    *(f"field-semantic-alias:{alias_id}" for alias_id in alias_ids),
                ),
                status=MemoryConflictStatus.OPEN,
                detected_at=candidate.submitted_at,
                resolved_at=None,
                resolution_decision_id=None,
                field_alias_candidate_ids=(candidate.candidate_id,),
                candidate_field_paths=candidate_paths,
            )
        )

    async def _populate_draft_catalog(
        self,
        *,
        tenant_id: str,
        catalog_version: FieldSemanticCatalogVersion,
        reviewer_id: str,
        reason: str,
        idempotency_key: str,
        decided_at: datetime,
        source_aliases: Sequence[FieldAlias],
        promoted_candidate: FieldAliasCandidate | None,
    ) -> None:
        aliases: dict[
            tuple[str, str, str, bool],
            tuple[str, str, tuple[FieldContextAnchor, ...]],
        ] = {}
        for alias in source_aliases:
            aliases[
                (
                    alias.document_type,
                    alias.canonical_field_path,
                    alias.normalized_alias,
                    alias.is_negative,
                )
            ] = (alias.alias_text, alias.submitted_by, alias.context_anchors)
        if promoted_candidate is not None:
            aliases[
                (
                    promoted_candidate.document_type,
                    promoted_candidate.canonical_field_path,
                    promoted_candidate.normalized_alias,
                    False,
                )
            ] = (
                promoted_candidate.alias_text,
                reviewer_id,
                promoted_candidate.context_anchors,
            )
        for key in sorted(aliases):
            document_type, field_path, normalized_alias, is_negative = key
            alias_text, submitted_by, anchors = aliases[key]
            alias_id = self._promoted_alias_id(
                tenant_id,
                catalog_version,
                field_path,
                normalized_alias,
                is_negative,
            )
            existing = await self._aliases.get_alias(tenant_id, alias_id)
            if existing is None:
                await self._catalog.submit_alias(
                    FieldAlias(
                        alias_id=alias_id,
                        tenant_id=tenant_id,
                        schema_version=self._schema_version,
                        document_type=document_type,
                        canonical_field_path=field_path,
                        alias_text=alias_text,
                        normalized_alias=normalized_alias,
                        is_negative=is_negative,
                        context_anchors=anchors,
                        catalog_version=catalog_version,
                        status=FieldAliasStatus.PENDING,
                        submitted_by=submitted_by,
                        submitted_at=decided_at,
                        reviewed_by=None,
                        reviewed_at=None,
                        review_reason=None,
                    )
                )
                existing = await self._aliases.get_alias(tenant_id, alias_id)
            if existing is None:
                raise ResourceConflictError("Draft Catalog alias was not persisted")
            if existing.status is FieldAliasStatus.PENDING:
                await self._catalog.decide_alias(
                    tenant_id,
                    alias_id,
                    FieldAliasStatus.APPROVED,
                    reviewer_id,
                    reason,
                    f"{idempotency_key}:catalog-alias:{alias_id}",
                    decided_at,
                )
            elif existing.status is not FieldAliasStatus.APPROVED:
                raise ResourceConflictError("Draft Catalog contains a non-approved alias")

    async def _require_tenant_candidate(
        self,
        tenant_id: str,
        candidate_id: str,
    ) -> FieldAliasCandidate:
        candidate = await self._candidates.get(tenant_id, candidate_id)
        if candidate is None:
            raise ResourceNotFoundError("Tenant alias candidate was not found")
        return candidate

    def _candidate_decision(
        self,
        *,
        candidate: FieldAliasCandidate,
        status: FieldAliasStatus,
        authority: FieldAliasCandidateDecisionAuthority,
        reviewer_id: str,
        reason: str,
        idempotency_key: str,
        decided_at: datetime,
        promoted_catalog_version: FieldSemanticCatalogVersion | None = None,
    ) -> FieldAliasCandidateDecision:
        key_hash = self._digest_text(idempotency_key)
        return FieldAliasCandidateDecision(
            decision_id=self._digest_text(
                f"field-alias-candidate-decision\0{candidate.candidate_id}\0{key_hash}"
            ),
            candidate_id=candidate.candidate_id,
            scope=candidate.scope,
            previous_status=candidate.status,
            status=status,
            authority=authority,
            reviewer_id=reviewer_id,
            reason=reason,
            idempotency_key_hash=key_hash,
            previous_revision=candidate.revision,
            revision=candidate.revision + 1,
            policy_version=self._policy.version,
            decided_at=decided_at,
            promoted_catalog_version=promoted_catalog_version,
        )

    async def _replay_candidate_decision(
        self,
        *,
        tenant_id: str | None,
        candidate_id: str,
        status: FieldAliasStatus,
        authority: FieldAliasCandidateDecisionAuthority,
        reviewer_id: str,
        reason: str,
        idempotency_key: str,
        expected_revision: int,
        audit_event: GovernanceAuditEvent | None,
    ) -> FieldAliasCandidate | None:
        key_hash = self._digest_text(idempotency_key)
        replay = await self._candidates.get_decision_by_idempotency_hash(
            tenant_id,
            candidate_id,
            key_hash,
        )
        if replay is None:
            return None
        if any(
            (
                replay.status is not status,
                replay.authority is not authority,
                replay.reviewer_id != reviewer_id,
                replay.reason != reason,
                replay.previous_revision != expected_revision,
            )
        ):
            raise ResourceConflictError(
                "Alias candidate idempotency key is bound to another request"
            )
        return await self._candidates.decide(
            replay,
            tenant_id=tenant_id,
            expected_revision=expected_revision,
            audit_event=audit_event,
        )

    @staticmethod
    def _require_expected_revision(expected_revision: int) -> None:
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")

    @staticmethod
    def _require_current_revision(
        candidate: FieldAliasCandidate,
        expected_revision: int,
    ) -> None:
        if candidate.revision != expected_revision:
            raise ResourceConflictError("Alias candidate revision is stale")

    def _candidate_anchors(
        self,
        candidate_id: str,
        evidence: FieldBindingEvidence,
    ) -> tuple[FieldContextAnchor, ...]:
        context = evidence.semantic_context
        if context is None or context.reason_codes:
            return ()
        scopes = {candidate.source_scope for candidate in evidence.association_candidates}
        components = tuple(
            component
            for component in context.components
            if component.verified
            and component.source_scope in scopes
            and component.kind in {"region_title", "group_header", "column_header", "qualifier"}
            and component.bounding_box != evidence.bounding_box
            and normalize_field_label(component.text)
            not in {
                evidence.normalized_label,
                normalize_field_label(evidence.current_value_text or ""),
            }
        )
        # 仅结构锚点进入待治理候选；单图距离和当前业务值不成为通用条件。
        observations = tuple(
            item
            for item in evidence.context_observations
            if any(
                item.normalized_text == normalize_field_label(component.text)
                for component in components
            )
        )
        return tuple(
            FieldContextAnchor(
                anchor_id=self._digest_text(
                    f"field-alias-candidate-anchor\0{candidate_id}\0{ordinal}"
                ),
                text=item.text,
                normalized_text=item.normalized_text,
                relation=item.relation,
                max_distance=None,
                is_negative=False,
            )
            for ordinal, item in enumerate(observations)
        )

    def _template_fingerprint(
        self,
        tenant_id: str,
        template_features: Mapping[str, JsonValue],
    ) -> str | None:
        if not template_features:
            return None
        payload = self._canonical(dict(template_features))
        return hmac.new(
            self._template_fingerprint_salt.encode("utf-8"),
            f"field-alias-template\0{tenant_id}\0{payload}".encode(),
            sha256,
        ).hexdigest()

    def _tenant_digest(
        self,
        tenant_id: str,
        namespace: str,
        payload: object,
    ) -> str:
        return hmac.new(
            self._fingerprint_salt.encode("utf-8"),
            f"{namespace}\0{tenant_id}\0{self._canonical(payload)}".encode(),
            sha256,
        ).hexdigest()

    def _global_digest(self, namespace: str, payload: object) -> str:
        if self._global_hash_salt is None:
            raise ServiceUnavailableError("Global field alias hashing is not configured")
        return hmac.new(
            self._global_hash_salt.encode("utf-8"),
            f"{namespace}\0{self._canonical(payload)}".encode(),
            sha256,
        ).hexdigest()

    @staticmethod
    def _promoted_alias_id(
        tenant_id: str,
        catalog_version: FieldSemanticCatalogVersion,
        canonical_field_path: str,
        normalized_alias: str,
        is_negative: bool,
    ) -> str:
        identity = (
            f"field-alias-catalog-entry\0{tenant_id}\0{catalog_version.value}\0"
            f"{canonical_field_path}\0{normalized_alias}\0{int(is_negative)}"
        )
        return sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _canonical_labels(field_path: str, display_name: str) -> frozenset[str]:
        return frozenset(
            {
                normalize_field_label(field_path),
                normalize_field_label(field_path.rsplit(".", 1)[-1]),
                normalize_field_label(display_name),
            }
        )

    def _schema_version_for_catalog(
        self,
        tenant_id: str,
        catalog_version: FieldSemanticCatalogVersion,
    ) -> str:
        del tenant_id, catalog_version
        return self._schema_version

    @staticmethod
    def _canonical(value: object) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    @staticmethod
    def _digest_text(value: str) -> str:
        return sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _require_permission(
        context: TrustedTenantContext,
        permission: MemoryPermission,
    ) -> None:
        if not context.permits(permission):
            raise ForbiddenError(f"Missing required permission: {permission.value}")

    @classmethod
    def _normalized(cls, name: str, value: str) -> str:
        cls._require_text(name, value)
        return value

    @staticmethod
    def _require_text(name: str, value: str) -> None:
        if not value.strip() or value != value.strip():
            raise ValueError(f"{name} must be non-empty and normalized")

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Field alias learning clock must be timezone-aware")
        return now
