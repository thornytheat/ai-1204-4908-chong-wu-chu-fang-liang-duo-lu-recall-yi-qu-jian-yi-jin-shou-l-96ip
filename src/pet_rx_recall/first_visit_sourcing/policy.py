"""Pure first-visit source policy: mode resolution, clinical grading, bounded popularity selection.

The policy's ruling on group shared popularity (see docs/FIRST_VISIT_SOURCE_POLICY.md):

* Shared heat is NEVER clinical evidence and can NEVER enter a list on its own.
* Clinical STRONG/MODERATE candidates form the immutable-ranked backbone ordered by
  clinical evidence only; popularity cannot move them.
* WEAK (clinically uncertain) candidates may only enter through a capped supplement
  track backed by the active behavioral signal (group heat before campus maturity,
  own-clinic repurchase after maturity), with explicit source labels and vet review.
* Candidates with zero clinical trace are hard-excluded regardless of heat.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import canonical_sha256
from pet_rx_recall.first_visit_sourcing.contracts import (
    BLOCK_CLINICAL_BACKBONE,
    BLOCK_CLINICAL_FALLBACK,
    BLOCK_OWN_REPURCHASE_RANKED,
    BLOCK_POPULARITY_SUPPLEMENT,
    MODE_GROUP_SHARED_FIRST_VISIT,
    MODE_OWN_CLINIC_REPURCHASE,
    REASON_CAP_LIST_SIZE,
    REASON_CAP_SUPPLEMENT_SLOTS,
    REASON_EXCLUDED_NO_TRACE,
    REASON_SELECTED_OWN_RANKED,
    REASON_SELECTED_SUPPLEMENT,
    REASON_WEAK_UNBACKED,
    ROLE_CLINICAL_ANCHOR,
    ROLE_OWN_CLINIC_REPURCHASE,
    ROLE_GROUP_POPULARITY_SUPPLEMENT,
    TIER_MODERATE,
    TIER_NO_TRACE,
    TIER_STRONG,
    TIER_WEAK_UNCERTAIN,
    ClinicRepurchaseRecord,
    FirstVisitPolicyConfig,
    GroupPopularityEpoch,
    GroupPopularitySignal,
    OwnRepurchaseAggregate,
    PolicyScreeningItem,
    SourceModeDecision,
)
from pet_rx_recall.pet_offer_assembler.contracts import CompliantDietOffer
from pet_rx_recall.symptom_channel_recall.contracts import PetDietRecord, PetSymptomQuery

TIER_ORDER = {TIER_STRONG: 0, TIER_MODERATE: 1, TIER_WEAK_UNCERTAIN: 2, TIER_NO_TRACE: 3}

MODE_REASON_GROUP_COLD = "FV_MODE_GROUP_COLD_START"
MODE_REASON_OWN_MATURE = "FV_MODE_OWN_REPURCHASE_MATURE"


@dataclass(frozen=True)
class EvidenceGrade:
    tier: str
    clinical_score: float
    bm25_norm: float


@dataclass
class GateCandidate:
    """A candidate that passed M3 permit + M4 quarantine + M5 lot gates."""

    sku_id: str
    diet: PetDietRecord
    offer: CompliantDietOffer
    fused_score: float | None
    calibrated_prob: float | None
    bm25_raw: float
    matched_symptoms: tuple[str, ...]
    nutrient_cosine: float
    grade: EvidenceGrade
    group_signal: GroupPopularitySignal | None = None
    own_aggregate: OwnRepurchaseAggregate | None = None
    pool_origin: str = "clinical_pipeline"  # clinical_pipeline | group_pool | own_pool


@dataclass(frozen=True)
class SelectedSlot:
    candidate: GateCandidate
    role: str
    block: str
    policy_rank_score: float
    decision_code: str


@dataclass
class PolicySelection:
    mode: str
    selected: tuple[SelectedSlot, ...]
    screening: tuple[PolicyScreeningItem, ...]
    ordered_passed: tuple[GateCandidate, ...]
    funnel: dict[str, int]
    supplement_count: int


# -- mode resolution ---------------------------------------------------------

def summarize_own_records(records: Sequence[ClinicRepurchaseRecord]) -> dict[str, Any]:
    events = sum(int(r.order_count) for r in records)
    total_count = sum(int(r.repurchase_count) for r in records)
    distinct_skus = len({r.sku_id for r in records})
    hash_basis = canonical_sha256(
        [r.to_dict() for r in sorted(records, key=lambda r: r.record_id)]
    )
    return {
        "events": events,
        "total_count": total_count,
        "distinct_skus": distinct_skus,
        "snapshot_hash": hash_basis,
    }


def resolve_source_mode(
    clinic_id: str,
    species: str,
    visible_records: Sequence[ClinicRepurchaseRecord],
    cfg: FirstVisitPolicyConfig,
) -> SourceModeDecision:
    """Decide GROUP shared-heat cold start vs OWN-clinic repurchase for clinic x species."""
    summary = summarize_own_records(visible_records)
    metrics = {
        "repurchase_events": summary["events"],
        "total_repurchase_count": summary["total_count"],
        "distinct_skus": summary["distinct_skus"],
        "visible_records": len(visible_records),
    }
    thresholds = {
        "min_repurchase_events": cfg.own_min_events,
        "min_total_count": cfg.own_min_total_count,
        "min_distinct_skus": cfg.own_min_distinct_skus,
    }
    mature = (
        summary["events"] >= cfg.own_min_events
        and summary["total_count"] >= cfg.own_min_total_count
        and summary["distinct_skus"] >= cfg.own_min_distinct_skus
    )
    if mature:
        return SourceModeDecision(
            clinic_id=clinic_id,
            species=species,
            mode=MODE_OWN_CLINIC_REPURCHASE,
            mature=True,
            reason_code=MODE_REASON_OWN_MATURE,
            reason_zh=(
                f"本院（{clinic_id}）在 {species} 物种已积累复购："
                f"{metrics['repurchase_events']} 个复购事件 / {metrics['total_repurchase_count']} 件 / "
                f"{metrics['distinct_skus']} 个 SKU，达到成熟阈值 "
                f"（事件≥{cfg.own_min_events}、件数≥{cfg.own_min_total_count}、SKU≥{cfg.own_min_distinct_skus}）；"
                "后续新单改用本院复购信号排序，集团共享热度退出排序。"
            ),
            metrics=metrics,
            thresholds=thresholds,
            visible_record_count=len(visible_records),
            own_snapshot_hash=summary["snapshot_hash"],
        )
    return SourceModeDecision(
        clinic_id=clinic_id,
        species=species,
        mode=MODE_GROUP_SHARED_FIRST_VISIT,
        mature=False,
        reason_code=MODE_REASON_GROUP_COLD,
        reason_zh=(
            f"本院（{clinic_id}）在 {species} 物种的本院复购尚未成熟："
            f"{metrics['repurchase_events']} 个事件 / {metrics['total_repurchase_count']} 件 / "
            f"{metrics['distinct_skus']} 个 SKU（阈值 事件≥{cfg.own_min_events}、"
            f"件数≥{cfg.own_min_total_count}、SKU≥{cfg.own_min_distinct_skus}）；"
            f"首诊冷启动启用集团共享热度，但仅可作为受硬门与席位上限约束的覆盖补充信号。"
        ),
        metrics=metrics,
        thresholds=thresholds,
        visible_record_count=len(visible_records),
        own_snapshot_hash=summary["snapshot_hash"],
    )


def compute_own_affinity(
    total_repurchase_count: int,
    matched_symptom_count: int,
    weight_tier_matches: bool,
    cfg: FirstVisitPolicyConfig,
) -> float:
    """Same behavioral affinity shape as M1's clinic repurchase channel, fed by OWN records."""
    affinity = math.log1p(max(0, total_repurchase_count)) * (1.0 + 0.35 * max(0, matched_symptom_count))
    if weight_tier_matches:
        affinity *= 1.0 + cfg.weight_tier_bonus
    return affinity


def aggregate_own_by_sku(
    records: Sequence[ClinicRepurchaseRecord],
    query: PetSymptomQuery,
    diets_by_sku: dict[str, PetDietRecord],
    cfg: FirstVisitPolicyConfig,
) -> dict[str, OwnRepurchaseAggregate]:
    """Aggregate visible own-clinic records per SKU and attach the query-specific affinity."""
    buckets: dict[str, dict[str, Any]] = {}
    for rec in records:
        bucket = buckets.setdefault(
            rec.sku_id,
            {
                "count": 0,
                "orders": 0,
                "record_count": 0,
                "batches": set(),
                "events": [],
            },
        )
        bucket["count"] += int(rec.repurchase_count)
        bucket["orders"] += int(rec.order_count)
        bucket["record_count"] += 1
        bucket["batches"].add(rec.source_batch)
        bucket["events"].append(rec.event_time)

    result: dict[str, OwnRepurchaseAggregate] = {}
    for sku_id, bucket in buckets.items():
        diet = diets_by_sku.get(sku_id)
        matched = 0
        tier_match = False
        if diet is not None:
            token_set = set(diet.symptom_tokens) | set(diet.indications)
            matched = sum(1 for tok in dict.fromkeys(query.symptoms) if tok in token_set)
            tier_match = query.weight_tier in diet.weight_tiers
        affinity = compute_own_affinity(bucket["count"], matched, tier_match, cfg)
        events = sorted(bucket["events"])
        result[sku_id] = OwnRepurchaseAggregate(
            clinic_id=records[0].clinic_id if records else cfg.clinic_id_default,
            species=query.species,
            sku_id=sku_id,
            total_repurchase_count=bucket["count"],
            total_order_count=bucket["orders"],
            record_count=bucket["record_count"],
            source_batches=tuple(sorted(bucket["batches"])),
            event_window_start=events[0] if events else "",
            event_window_end=events[-1] if events else "",
            affinity=affinity,
        )
    return result


# -- clinical grading --------------------------------------------------------

def grade_clinical(
    bm25_raw: float,
    matched_symptoms: Sequence[str],
    nutrient_cosine: float,
    peak_bm25: float,
    cfg: FirstVisitPolicyConfig,
) -> EvidenceGrade:
    bm25_norm = (bm25_raw / peak_bm25) if peak_bm25 > 1e-12 else 0.0
    clinical_score = max(0.0, min(1.0, cfg.bm25_weight * bm25_norm + cfg.nutrient_weight * nutrient_cosine))
    n_matches = len(tuple(dict.fromkeys(matched_symptoms)))
    cosine = max(0.0, min(1.0, nutrient_cosine))
    if n_matches >= cfg.strong_min_matches and cosine >= cfg.strong_min_cos:
        tier = TIER_STRONG
    elif n_matches >= cfg.moderate_min_matches and cosine >= cfg.moderate_min_cos:
        tier = TIER_MODERATE
    elif n_matches >= 1 or cosine >= cfg.weak_min_cos:
        tier = TIER_WEAK_UNCERTAIN
    else:
        tier = TIER_NO_TRACE
    return EvidenceGrade(tier=tier, clinical_score=clinical_score, bm25_norm=bm25_norm)


def _heat_log(signal: GroupPopularitySignal | None) -> float:
    return math.log1p(signal.group_repurchase_count) if signal is not None else 0.0


# -- selection ---------------------------------------------------------------

def _screening(
    cand: GateCandidate,
    code: str,
    reason_zh: str,
    detail: dict[str, Any] | None = None,
) -> PolicyScreeningItem:
    return PolicyScreeningItem(
        sku_id=cand.sku_id,
        diet_name=cand.diet.name,
        decision_code=code,
        reason_zh=reason_zh,
        clinical_tier=cand.grade.tier,
        clinical_score=cand.grade.clinical_score,
        detail=detail or {},
    )


def select_first_visit(
    request: PrescriptionRequest,
    cfg: FirstVisitPolicyConfig,
    mode_decision: SourceModeDecision,
    gate_candidates: Sequence[GateCandidate],
    popularity_epoch: GroupPopularityEpoch | None,
) -> PolicySelection:
    """Apply the codified role of popularity and produce the ordered delivered slots."""
    mode = mode_decision.mode
    passed = list(gate_candidates)
    screening: list[PolicyScreeningItem] = []
    selected_slots: list[SelectedSlot] = []

    group_signals = {s.sku_id: s for s in (popularity_epoch.signals_for(request.query.species) if popularity_epoch else ())}
    heat_peak_log = max((_heat_log(sig) for sig in group_signals.values()), default=0.0)

    def heat_norm(cand: GateCandidate) -> float:
        if cand.group_signal is None or heat_peak_log <= 0:
            return 0.0
        return max(0.0, min(1.0, _heat_log(cand.group_signal) / heat_peak_log))

    if mode == MODE_GROUP_SHARED_FIRST_VISIT:
        anchors = [c for c in passed if c.grade.tier in (TIER_STRONG, TIER_MODERATE)]
        weak = [c for c in passed if c.grade.tier == TIER_WEAK_UNCERTAIN]
        no_trace = [c for c in passed if c.grade.tier == TIER_NO_TRACE]

        anchors.sort(
            key=lambda c: (
                TIER_ORDER[c.grade.tier],
                -c.grade.clinical_score,
                -(c.fused_score or 0.0),
                c.sku_id,
            )
        )
        for cand in anchors:
            selected_slots.append(
                SelectedSlot(
                    candidate=cand,
                    role=ROLE_CLINICAL_ANCHOR,
                    block=BLOCK_CLINICAL_BACKBONE,
                    policy_rank_score=cand.grade.clinical_score,
                    decision_code="FV_SELECTED_CLINICAL_ANCHOR",
                )
            )

        weak.sort(
            key=lambda c: (
                -c.grade.clinical_score,
                -_heat_log(c.group_signal),
                c.sku_id,
            )
        )

        # Share cap: supplements may not exceed max_share_of_list of the anchor block.
        anchor_n = len(anchors)
        if cfg.max_share_of_list >= 1.0:
            share_cap = cfg.max_supplement_slots
        else:
            share_cap = int(
                math.floor(
                    (cfg.max_share_of_list / max(1e-9, 1.0 - cfg.max_share_of_list)) * anchor_n
                )
            )
        slot_limit = min(
            cfg.max_supplement_slots,
            share_cap,
            max(0, cfg.list_size_target - anchor_n),
        )
        supplements_taken = 0
        for cand in weak:
            has_heat_backing = cand.group_signal is not None
            clinically_admissible = cand.grade.clinical_score >= cfg.supplement_min_clinical_score
            if not has_heat_backing:
                screening.append(
                    _screening(
                        cand,
                        REASON_WEAK_UNBACKED,
                        "临床证据定级为把握不足（WEAK），但缺少集团共享热度背书，"
                        "首诊补充轨只接受有来源热度信号的候选，故不进入清单。",
                    )
                )
                continue
            if not clinically_admissible:
                screening.append(
                    _screening(
                        cand,
                        REASON_EXCLUDED_NO_TRACE,
                        f"虽有集团热度（{cand.group_signal.group_repurchase_count} 件），"
                        f"但综合临床分 {cand.grade.clinical_score:.3f} 低于补充准入线 "
                        f"{cfg.supplement_min_clinical_score:.2f}，热度不能补足临床缺口。",
                        detail={
                            "group_repurchase_count": cand.group_signal.group_repurchase_count,
                            "clinical_score": round(cand.grade.clinical_score, 6),
                            "supplement_min_clinical_score": cfg.supplement_min_clinical_score,
                        },
                    )
                )
                continue
            if supplements_taken >= slot_limit:
                screening.append(
                    _screening(
                        cand,
                        REASON_CAP_SUPPLEMENT_SLOTS,
                        f"集团热度补充席位上限为 {cfg.max_supplement_slots} 席且占比≤"
                        f"{cfg.max_share_of_list:.0%}（当前锚点 {anchor_n} 款，配额 {slot_limit} 席），"
                        "超出的高热度弱临床候选被裁剪，且一律排在临床锚点之后。",
                        detail={
                            "slot_limit": slot_limit,
                            "max_supplement_slots": cfg.max_supplement_slots,
                            "max_share_of_list": cfg.max_share_of_list,
                            "anchor_count": anchor_n,
                            "group_popularity_rank": cand.group_signal.popularity_rank,
                        },
                    )
                )
                continue
            supplements_taken += 1
            selected_slots.append(
                SelectedSlot(
                    candidate=cand,
                    role=ROLE_GROUP_POPULARITY_SUPPLEMENT,
                    block=BLOCK_POPULARITY_SUPPLEMENT,
                    policy_rank_score=round(0.6 * cand.grade.clinical_score + 0.4 * heat_norm(cand), 6),
                    decision_code=REASON_SELECTED_SUPPLEMENT,
                )
            )

        for cand in no_trace:
            sig = cand.group_signal
            screening.append(
                _screening(
                    cand,
                    REASON_EXCLUDED_NO_TRACE,
                    (
                        f"集团热度 {sig.group_repurchase_count} 件/排名 {sig.popularity_rank} 看似很高，"
                        f"但与本处方无病症词命中（BM25={cand.bm25_raw:.3f}）、"
                        f"营养余弦仅 {cand.nutrient_cosine:.3f}，未过临床痕迹硬门；"
                        "共享热度不得把零临床依据的别院高频粮推入首诊清单。"
                        if sig is not None
                        else "无任何临床证据痕迹（无病症词命中且营养相似度低于弱证据线），"
                        "任何热度信号都不能替代临床依据，硬门排除。"
                    ),
                    detail={
                        "bm25_raw": round(cand.bm25_raw, 6),
                        "nutrient_cosine": round(cand.nutrient_cosine, 6),
                        "matched_symptoms": list(cand.matched_symptoms),
                        "group_repurchase_count": sig.group_repurchase_count if sig else 0,
                        "group_popularity_rank": sig.popularity_rank if sig else None,
                    },
                )
            )

        ordered_passed = tuple(
            slot.candidate for slot in selected_slots
        ) + tuple(
            cand
            for cand in passed
            if cand.sku_id not in {slot.candidate.sku_id for slot in selected_slots}
        )
        funnel = {
            "gate_passed": len(passed),
            "clinical_anchors": anchor_n,
            "weak_candidates": len(weak),
            "no_clinical_trace": len(no_trace),
            "supplements_selected": supplements_taken,
            "policy_selected": len(selected_slots),
            "policy_screened": len(screening),
        }
        return PolicySelection(
            mode=mode,
            selected=tuple(selected_slots),
            screening=tuple(screening),
            ordered_passed=ordered_passed,
            funnel=funnel,
            supplement_count=supplements_taken,
        )

    # OWN_CLINIC_REPURCHASE mode -------------------------------------------------
    qualified = [c for c in passed if c.grade.tier != TIER_NO_TRACE]
    no_trace = [c for c in passed if c.grade.tier == TIER_NO_TRACE]

    max_affinity = max(
        (c.own_aggregate.affinity for c in qualified if c.own_aggregate is not None),
        default=0.0,
    )
    qualified.sort(
        key=lambda c: (
            -(c.own_aggregate.affinity if c.own_aggregate is not None else 0.0),
            -c.grade.clinical_score,
            -(c.fused_score or 0.0),
            c.sku_id,
        )
    )

    for cand in no_trace:
        agg = cand.own_aggregate
        screening.append(
            _screening(
                cand,
                REASON_EXCLUDED_NO_TRACE,
                (
                    "本院复购记录虽存在，但该 SKU 与本处方查询无临床证据痕迹；"
                    "切换本院复购只改变行为信号来源，不解除临床痕迹硬门与合规门。"
                    if agg is not None
                    else "无临床证据痕迹且无本院复购支撑，不得进入新单清单。"
                ),
                detail={
                    "bm25_raw": round(cand.bm25_raw, 6),
                    "nutrient_cosine": round(cand.nutrient_cosine, 6),
                    "own_total_count": agg.total_repurchase_count if agg else 0,
                },
            )
        )

    taken = 0
    for cand in qualified:
        if taken >= cfg.list_size_target:
            screening.append(
                _screening(
                    cand,
                    REASON_CAP_LIST_SIZE,
                    f"清单目标长度 {cfg.list_size_target} 款，超出部分按本院复购亲和度排序后裁剪。",
                    detail={"list_size_target": cfg.list_size_target},
                )
            )
            continue
        taken += 1
        if cand.own_aggregate is not None:
            rank_score = (
                round(cand.own_aggregate.affinity / max_affinity, 6) if max_affinity > 0 else cand.grade.clinical_score
            )
            selected_slots.append(
                SelectedSlot(
                    candidate=cand,
                    role=ROLE_OWN_CLINIC_REPURCHASE,
                    block=BLOCK_OWN_REPURCHASE_RANKED,
                    policy_rank_score=rank_score,
                    decision_code=REASON_SELECTED_OWN_RANKED,
                )
            )
        elif cand.grade.tier in (TIER_STRONG, TIER_MODERATE):
            selected_slots.append(
                SelectedSlot(
                    candidate=cand,
                    role=ROLE_CLINICAL_ANCHOR,
                    block=BLOCK_CLINICAL_FALLBACK,
                    policy_rank_score=cand.grade.clinical_score,
                    decision_code="FV_SELECTED_CLINICAL_ANCHOR",
                )
            )
        else:
            screening.append(
                _screening(
                    cand,
                    REASON_WEAK_UNBACKED,
                    "临床证据把握不足且该 SKU 尚无本院复购记录支撑，"
                    "成熟模式下不再使用集团热度补充，故不进入本新单。",
                )
            )

    selected_skus = {slot.candidate.sku_id for slot in selected_slots}
    ordered_passed = tuple(slot.candidate for slot in selected_slots) + tuple(
        cand for cand in passed if cand.sku_id not in selected_skus
    )
    funnel = {
        "gate_passed": len(passed),
        "clinically_qualified": len(qualified),
        "no_clinical_trace": len(no_trace),
        "own_repurchase_ranked": sum(
            1 for slot in selected_slots if slot.role == ROLE_OWN_CLINIC_REPURCHASE
        ),
        "clinical_fallback": sum(
            1 for slot in selected_slots if slot.role == ROLE_CLINICAL_ANCHOR
        ),
        "policy_selected": len(selected_slots),
        "policy_screened": len(screening),
    }
    return PolicySelection(
        mode=mode,
        selected=tuple(selected_slots),
        screening=tuple(screening),
        ordered_passed=ordered_passed,
        funnel=funnel,
        supplement_count=0,
    )
