"""Data contracts for M8 first-visit source governance and provenance-annotated lists."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pet_rx_recall.core.vet_store_db import canonical_sha256
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery

# Source modes ---------------------------------------------------------------

MODE_GROUP_SHARED_FIRST_VISIT = "GROUP_SHARED_FIRST_VISIT"
MODE_OWN_CLINIC_REPURCHASE = "OWN_CLINIC_REPURCHASE"

# Candidate source roles in the delivered list ------------------------------

ROLE_CLINICAL_ANCHOR = "CLINICAL_ANCHOR"
ROLE_GROUP_POPULARITY_SUPPLEMENT = "GROUP_POPULARITY_SUPPLEMENT"
ROLE_OWN_CLINIC_REPURCHASE = "OWN_CLINIC_REPURCHASE"

BLOCK_CLINICAL_BACKBONE = "CLINICAL_BACKBONE"
BLOCK_POPULARITY_SUPPLEMENT = "POPULARITY_SUPPLEMENT"
BLOCK_OWN_REPURCHASE_RANKED = "OWN_REPURCHASE_RANKED"
BLOCK_CLINICAL_FALLBACK = "CLINICAL_BACKBONE_FALLBACK"

# Clinical evidence tiers ----------------------------------------------------

TIER_STRONG = "STRONG_CLINICAL"
TIER_MODERATE = "MODERATE_CLINICAL"
TIER_WEAK_UNCERTAIN = "WEAK_CLINICAL_UNCERTAIN"
TIER_NO_TRACE = "NO_CLINICAL_TRACE"

# Policy screening reason codes ---------------------------------------------

REASON_SELECTED_ANCHOR = "FV_SELECTED_CLINICAL_ANCHOR"
REASON_SELECTED_SUPPLEMENT = "FV_SELECTED_GROUP_POPULARITY_SUPPLEMENT"
REASON_SELECTED_OWN_RANKED = "FV_SELECTED_OWN_REPURCHASE"
REASON_EXCLUDED_NO_TRACE = "FV_EXCLUDE_POPULARITY_ONLY_NO_CLINICAL_TRACE"
REASON_WEAK_UNBACKED = "FV_EXCLUDE_WEAK_UNBACKED"
REASON_CAP_SUPPLEMENT_SLOTS = "FV_SUPPLEMENT_SLOT_CAP_TRIMMED"
REASON_CAP_LIST_SIZE = "FV_LIST_SIZE_CAP_TRIMMED"
REASON_GATE_BLOCKED = "FV_COMPLIANCE_GATE_BLOCKED"
REASON_OOD = "FV_OOD_ABSTAIN"


@dataclass(frozen=True)
class FirstVisitPolicyConfig:
    """Policy knobs deciding what shared popularity is allowed to do on a first visit."""

    policy_version: str = "fv-source-policy-2026.12.r1"
    clinic_id_default: str = "CLINIC-NEW-01"
    list_size_target: int = 5
    bm25_weight: float = 0.5
    nutrient_weight: float = 0.5
    strong_min_matches: int = 2
    strong_min_cos: float = 0.65
    moderate_min_matches: int = 1
    moderate_min_cos: float = 0.50
    weak_min_cos: float = 0.30
    supplement_min_clinical_score: float = 0.15
    group_pool_size: int = 10
    max_supplement_slots: int = 2
    max_share_of_list: float = 0.4
    own_min_events: int = 6
    own_min_total_count: int = 20
    own_min_distinct_skus: int = 2
    own_pool_size: int = 10
    weight_tier_bonus: float = 0.018

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> "FirstVisitPolicyConfig":
        fv = (policy or {}).get("first_visit", {}) or {}
        clin = fv.get("clinical", {}) or {}
        grp = fv.get("group_popularity", {}) or {}
        own = fv.get("own_repurchase", {}) or {}
        return cls(
            policy_version=str(fv.get("policy_version", cls.policy_version)),
            clinic_id_default=str(fv.get("clinic_id_default", cls.clinic_id_default)),
            list_size_target=max(1, int(fv.get("list_size_target", cls.list_size_target))),
            bm25_weight=float(clin.get("bm25_weight", cls.bm25_weight)),
            nutrient_weight=float(clin.get("nutrient_weight", cls.nutrient_weight)),
            strong_min_matches=int(clin.get("strong_min_symptom_matches", cls.strong_min_matches)),
            strong_min_cos=float(clin.get("strong_min_nutrient_cosine", cls.strong_min_cos)),
            moderate_min_matches=int(
                clin.get("moderate_min_symptom_matches", cls.moderate_min_matches)
            ),
            moderate_min_cos=float(clin.get("moderate_min_nutrient_cosine", cls.moderate_min_cos)),
            weak_min_cos=float(clin.get("weak_min_nutrient_cosine", cls.weak_min_cos)),
            supplement_min_clinical_score=float(
                clin.get("supplement_min_clinical_score", cls.supplement_min_clinical_score)
            ),
            group_pool_size=max(1, int(grp.get("pool_size", cls.group_pool_size))),
            max_supplement_slots=max(0, int(grp.get("max_supplement_slots", cls.max_supplement_slots))),
            max_share_of_list=float(grp.get("max_share_of_list", cls.max_share_of_list)),
            own_min_events=max(1, int(own.get("maturity_min_repurchase_events", cls.own_min_events))),
            own_min_total_count=max(1, int(own.get("maturity_min_total_count", cls.own_min_total_count))),
            own_min_distinct_skus=max(1, int(own.get("maturity_min_distinct_skus", cls.own_min_distinct_skus))),
            own_pool_size=max(1, int(own.get("pool_size", cls.own_pool_size))),
            weight_tier_bonus=float(own.get("weight_tier_bonus", cls.weight_tier_bonus)),
        )

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def hash(self) -> str:
        return canonical_sha256(self.to_dict())


@dataclass(frozen=True)
class GroupPopularitySignal:
    """One SKU's chain-wide shared popularity signal from the group data platform."""

    sku_id: str
    species: str
    group_repurchase_count: int
    group_order_count: int
    active_campus_count: int
    popularity_rank: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GroupPopularitySignal":
        return cls(
            sku_id=str(raw["sku_id"]).strip(),
            species=str(raw["species"]).lower().strip(),
            group_repurchase_count=int(raw.get("group_repurchase_count", 0)),
            group_order_count=int(raw.get("group_order_count", 0)),
            active_campus_count=int(raw.get("active_campus_count", 0)),
            popularity_rank=int(raw.get("popularity_rank", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "species": self.species,
            "group_repurchase_count": self.group_repurchase_count,
            "group_order_count": self.group_order_count,
            "active_campus_count": self.active_campus_count,
            "popularity_rank": self.popularity_rank,
        }


@dataclass(frozen=True)
class GroupPopularityEpoch:
    """Versioned group shared-popularity snapshot with source provenance and content hash."""

    epoch_id: str
    published_at: str
    window_days: int
    source_name: str
    source_code: str
    coverage: dict[str, Any]
    disclaimer: str
    signals: tuple[GroupPopularitySignal, ...]
    content_hash: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GroupPopularityEpoch":
        return cls(
            epoch_id=str(raw["popularity_epoch_id"] or raw["epoch_id"]).strip(),
            published_at=str(raw.get("published_at", "")).strip(),
            window_days=int(raw.get("window_days", 90)),
            source_name=str(raw.get("source_name", "集团共享数据平台")),
            source_code=str(raw.get("source_code", "GROUP_SHARED_POPULARITY")),
            coverage=dict(raw.get("coverage", {})),
            disclaimer=str(raw.get("disclaimer", "")),
            signals=tuple(GroupPopularitySignal.from_dict(item) for item in raw.get("signals", [])),
            content_hash=str(raw.get("content_hash", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "popularity_epoch_id": self.epoch_id,
            "published_at": self.published_at,
            "window_days": self.window_days,
            "source_name": self.source_name,
            "source_code": self.source_code,
            "coverage": dict(self.coverage),
            "disclaimer": self.disclaimer,
            "signals": [item.to_dict() for item in self.signals],
            "content_hash": self.content_hash,
        }

    def signals_for(self, species: str) -> tuple[GroupPopularitySignal, ...]:
        return tuple(s for s in self.signals if s.species == species.lower().strip())


@dataclass(frozen=True)
class ClinicRepurchaseRecord:
    """One campus-owned repurchase ledger record; event_time is business time, ingested_at is system arrival."""

    record_id: str
    clinic_id: str
    species: str
    sku_id: str
    repurchase_count: int
    order_count: int
    event_time: str
    ingested_at: str
    source_batch: str
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ClinicRepurchaseRecord":
        return cls(
            record_id=str(raw["record_id"]).strip(),
            clinic_id=str(raw["clinic_id"]).strip(),
            species=str(raw["species"]).lower().strip(),
            sku_id=str(raw["sku_id"]).strip(),
            repurchase_count=max(0, int(raw.get("repurchase_count", 0))),
            order_count=max(0, int(raw.get("order_count", 0))),
            event_time=str(raw.get("event_time", "")).strip(),
            ingested_at=str(raw.get("ingested_at", raw.get("event_time", ""))).strip(),
            source_batch=str(raw.get("source_batch", "MANUAL")).strip(),
            note=str(raw.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "clinic_id": self.clinic_id,
            "species": self.species,
            "sku_id": self.sku_id,
            "repurchase_count": self.repurchase_count,
            "order_count": self.order_count,
            "event_time": self.event_time,
            "ingested_at": self.ingested_at,
            "source_batch": self.source_batch,
            "note": self.note,
        }


@dataclass(frozen=True)
class OwnRepurchaseAggregate:
    """Aggregated own-campus repurchase affinity for one clinic x species x SKU."""

    clinic_id: str
    species: str
    sku_id: str
    total_repurchase_count: int
    total_order_count: int
    record_count: int
    source_batches: tuple[str, ...]
    event_window_start: str
    event_window_end: str
    affinity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "clinic_id": self.clinic_id,
            "species": self.species,
            "sku_id": self.sku_id,
            "total_repurchase_count": self.total_repurchase_count,
            "total_order_count": self.total_order_count,
            "record_count": self.record_count,
            "source_batches": list(self.source_batches),
            "event_window_start": self.event_window_start,
            "event_window_end": self.event_window_end,
            "affinity": round(self.affinity, 6),
        }


@dataclass(frozen=True)
class SourceModeDecision:
    """Resolved sourcing mode for one clinic x species at a prescription submission time."""

    clinic_id: str
    species: str
    mode: str
    mature: bool
    reason_code: str
    reason_zh: str
    metrics: dict[str, int]
    thresholds: dict[str, int]
    visible_record_count: int
    own_snapshot_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clinic_id": self.clinic_id,
            "species": self.species,
            "mode": self.mode,
            "mature": self.mature,
            "reason_code": self.reason_code,
            "reason_zh": self.reason_zh,
            "metrics": dict(self.metrics),
            "thresholds": dict(self.thresholds),
            "visible_record_count": self.visible_record_count,
            "own_snapshot_hash": self.own_snapshot_hash,
        }


@dataclass(frozen=True)
class PrescriptionRequest:
    """An idempotent prescription delivery request bound to one prescription_id."""

    prescription_id: str
    clinic_id: str
    query: PetSymptomQuery
    submitted_at: str
    patient_label: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_clinic: str = "CLINIC-NEW-01") -> "PrescriptionRequest":
        if isinstance(raw.get("query"), dict):
            query_raw = dict(raw["query"])
        else:
            # Flat request shape: query fields live at the top level.
            query_raw = {
                key: value
                for key, value in raw.items()
                if key
                not in {"prescription_id", "clinic_id", "submitted_at", "patient_label", "top_k", "use_cache"}
            }
        query = PetSymptomQuery.from_dict(query_raw)
        submitted_at = str(raw.get("submitted_at") or query.eval_timestamp).strip()
        return cls(
            prescription_id=str(raw["prescription_id"]).strip(),
            clinic_id=str(raw.get("clinic_id") or default_clinic).strip(),
            query=query,
            submitted_at=submitted_at,
            patient_label=str(raw.get("patient_label", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescription_id": self.prescription_id,
            "clinic_id": self.clinic_id,
            "submitted_at": self.submitted_at,
            "patient_label": self.patient_label,
            "query": self.query.to_dict(),
        }


@dataclass(frozen=True)
class RecommendedOffer:
    """One delivered recommendation with its role, clinical grade, and full source trace."""

    rank: int
    sku_id: str
    diet_name: str
    source_role: str
    selection_block: str
    clinical_tier: str
    clinical_score: float
    bm25_raw_score: float
    nutrient_cosine: float
    matched_symptoms: tuple[str, ...]
    policy_rank_score: float
    fused_score: float | None
    calibrated_prob: float | None
    behavior_signal: dict[str, Any]
    evidence_sources: tuple[dict[str, Any], ...]
    compliance: dict[str, Any]
    vet_review_required: bool
    source_note_zh: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_id": self.sku_id,
            "diet_name": self.diet_name,
            "source_role": self.source_role,
            "selection_block": self.selection_block,
            "clinical_tier": self.clinical_tier,
            "clinical_score": round(self.clinical_score, 6),
            "bm25_raw_score": round(self.bm25_raw_score, 6),
            "nutrient_cosine": round(self.nutrient_cosine, 6),
            "matched_symptoms": list(self.matched_symptoms),
            "policy_rank_score": round(self.policy_rank_score, 6),
            "fused_score": None if self.fused_score is None else round(self.fused_score, 6),
            "calibrated_prob": None if self.calibrated_prob is None else round(self.calibrated_prob, 6),
            "behavior_signal": dict(self.behavior_signal),
            "evidence_sources": [dict(item) for item in self.evidence_sources],
            "compliance": dict(self.compliance),
            "vet_review_required": self.vet_review_required,
            "source_note_zh": self.source_note_zh,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RecommendedOffer":
        return cls(
            rank=int(raw["rank"]),
            sku_id=str(raw["sku_id"]),
            diet_name=str(raw["diet_name"]),
            source_role=str(raw["source_role"]),
            selection_block=str(raw["selection_block"]),
            clinical_tier=str(raw["clinical_tier"]),
            clinical_score=float(raw.get("clinical_score", 0.0)),
            bm25_raw_score=float(raw.get("bm25_raw_score", 0.0)),
            nutrient_cosine=float(raw.get("nutrient_cosine", 0.0)),
            matched_symptoms=tuple(raw.get("matched_symptoms", ())),
            policy_rank_score=float(raw.get("policy_rank_score", 0.0)),
            fused_score=raw.get("fused_score"),
            calibrated_prob=raw.get("calibrated_prob"),
            behavior_signal=dict(raw.get("behavior_signal", {})),
            evidence_sources=tuple(dict(item) for item in raw.get("evidence_sources", [])),
            compliance=dict(raw.get("compliance", {})),
            vet_review_required=bool(raw.get("vet_review_required", False)),
            source_note_zh=str(raw.get("source_note_zh", "")),
        )


@dataclass(frozen=True)
class PolicyScreeningItem:
    """A candidate considered by the first-visit policy but not placed in the delivered list."""

    sku_id: str
    diet_name: str
    decision_code: str
    reason_zh: str
    clinical_tier: str
    clinical_score: float
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "diet_name": self.diet_name,
            "decision_code": self.decision_code,
            "reason_zh": self.reason_zh,
            "clinical_tier": self.clinical_tier,
            "clinical_score": round(self.clinical_score, 6),
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PolicyScreeningItem":
        return cls(
            sku_id=str(raw["sku_id"]),
            diet_name=str(raw.get("diet_name", raw["sku_id"])),
            decision_code=str(raw["decision_code"]),
            reason_zh=str(raw.get("reason_zh", "")),
            clinical_tier=str(raw.get("clinical_tier", TIER_NO_TRACE)),
            clinical_score=float(raw.get("clinical_score", 0.0)),
            detail=dict(raw.get("detail", {})),
        )


@dataclass(frozen=True)
class FirstVisitRecommendation:
    """Immutable delivered compliance list with source explanations and idempotency metadata."""

    prescription_id: str
    clinic_id: str
    query_id: str
    species: str
    patient_label: str
    submitted_at: str
    delivered_at: str
    delivery_status: str
    replay: bool
    cache_status: str
    policy_version: str
    policy_hash: str
    source_mode: str
    mode_decision: dict[str, Any]
    popularity_epoch: dict[str, Any] | None
    input_state_hash: str
    snapshot_hash: str
    list_size_target: int
    offers: tuple[RecommendedOffer, ...]
    screening: tuple[PolicyScreeningItem, ...]
    blocked_items: tuple[dict[str, Any], ...]
    funnel: dict[str, int]
    audit: dict[str, Any]
    compliance_epochs: dict[str, str]
    source_statement_zh: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescription_id": self.prescription_id,
            "clinic_id": self.clinic_id,
            "query_id": self.query_id,
            "species": self.species,
            "patient_label": self.patient_label,
            "submitted_at": self.submitted_at,
            "delivered_at": self.delivered_at,
            "delivery_status": self.delivery_status,
            "replay": self.replay,
            "cache_status": self.cache_status,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "source_mode": self.source_mode,
            "mode_decision": dict(self.mode_decision),
            "popularity_epoch": None if self.popularity_epoch is None else dict(self.popularity_epoch),
            "input_state_hash": self.input_state_hash,
            "snapshot_hash": self.snapshot_hash,
            "list_size_target": self.list_size_target,
            "offers": [item.to_dict() for item in self.offers],
            "screening": [item.to_dict() for item in self.screening],
            "blocked_items": [dict(item) for item in self.blocked_items],
            "funnel": dict(self.funnel),
            "audit": dict(self.audit),
            "compliance_epochs": dict(self.compliance_epochs),
            "source_statement_zh": self.source_statement_zh,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FirstVisitRecommendation":
        return cls(
            prescription_id=str(raw["prescription_id"]),
            clinic_id=str(raw.get("clinic_id", "")),
            query_id=str(raw.get("query_id", "")),
            species=str(raw.get("species", "")),
            patient_label=str(raw.get("patient_label", "")),
            submitted_at=str(raw.get("submitted_at", "")),
            delivered_at=str(raw.get("delivered_at", "")),
            delivery_status=str(raw.get("delivery_status", "DELIVERED")),
            replay=bool(raw.get("replay", False)),
            cache_status=str(raw.get("cache_status", "")),
            policy_version=str(raw.get("policy_version", "")),
            policy_hash=str(raw.get("policy_hash", "")),
            source_mode=str(raw.get("source_mode", MODE_GROUP_SHARED_FIRST_VISIT)),
            mode_decision=dict(raw.get("mode_decision", {})),
            popularity_epoch=raw.get("popularity_epoch"),
            input_state_hash=str(raw.get("input_state_hash", "")),
            snapshot_hash=str(raw.get("snapshot_hash", "")),
            list_size_target=int(raw.get("list_size_target", 5)),
            offers=tuple(RecommendedOffer.from_dict(item) for item in raw.get("offers", [])),
            screening=tuple(PolicyScreeningItem.from_dict(item) for item in raw.get("screening", [])),
            blocked_items=tuple(dict(item) for item in raw.get("blocked_items", [])),
            funnel=dict(raw.get("funnel", {})),
            audit=dict(raw.get("audit", {})),
            compliance_epochs=dict(raw.get("compliance_epochs", {})),
            source_statement_zh=str(raw.get("source_statement_zh", "")),
        )
