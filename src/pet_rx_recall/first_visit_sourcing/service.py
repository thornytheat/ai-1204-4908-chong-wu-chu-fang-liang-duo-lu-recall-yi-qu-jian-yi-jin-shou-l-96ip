"""Public facade for M8 first-visit source governance and idempotent prescription delivery."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import VetStoreDB, atomic_write_json, canonical_sha256
from pet_rx_recall.first_visit_sourcing.contracts import (
    FirstVisitPolicyConfig,
    FirstVisitRecommendation,
    GroupPopularityEpoch,
    GroupPopularitySignal,
    PolicyScreeningItem,
    PrescriptionRequest,
    RecommendedOffer,
    SourceModeDecision,
    ClinicRepurchaseRecord,
)
from pet_rx_recall.first_visit_sourcing.policy import (
    GateCandidate,
    aggregate_own_by_sku,
    grade_clinical,
    resolve_source_mode,
    select_first_visit,
)
from pet_rx_recall.first_visit_sourcing.reporting import (
    build_evidence_sources,
    build_offer_note_zh,
    build_source_statement_zh,
    render_recommendation_markdown,
)
from pet_rx_recall.first_visit_sourcing.state_store import FirstVisitStateStore
from pet_rx_recall.pet_offer_assembler.contracts import (
    AssembledOfferResult,
    BlockedOfferNotice,
    CompliantDietOffer,
)
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.vet_recall_audit.service import VetRecallAuditService
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


class FirstVisitRecommendationService:
    """Delivers provenance-annotated first-visit lists with snapshot immutability and retry idempotency."""

    def __init__(
        self,
        store: VetStoreDB,
        recall_service: SymptomChannelRecallService,
        assembler_service: Any,
        permit_service: VetPermitCheckerService,
        quarantine_service: QuarantineRegionGateService,
        warehouse_service: WarehouseLotGuardService,
        audit_service: VetRecallAuditService,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._state = FirstVisitStateStore(store)
        self._recall = recall_service
        self._assembler = assembler_service
        self._permit = permit_service
        self._quarantine = quarantine_service
        self._warehouse = warehouse_service
        self._audit = audit_service
        self._cfg = FirstVisitPolicyConfig.from_policy(policy)
        self._policy_hash = self._cfg.hash()

    # -- policy / data loading ------------------------------------------------

    @property
    def config(self) -> FirstVisitPolicyConfig:
        return self._cfg

    @property
    def state_store(self) -> FirstVisitStateStore:
        return self._state

    def policy_overview(self) -> dict[str, Any]:
        return {
            "policy_version": self._cfg.policy_version,
            "policy_hash": self._policy_hash,
            "rules": self._cfg.to_dict(),
            "role_ruling": [
                "GROUP_SHARED_POPULARITY_IS_COVERAGE_SUPPLEMENT_ONLY",
                "CLINICAL_EVIDENCE_RANKS_ANCHORS_UNCHALLENGED",
                "ZERO_CLINICAL_TRACE_HARD_EXCLUDED",
                f"MAX_SUPPLEMENT_SLOTS={self._cfg.max_supplement_slots}",
                f"MAX_SUPPLEMENT_SHARE={self._cfg.max_share_of_list}",
                "OWN_CLINIC_REPURCHASE_AFTER_SPECIES_MATURITY",
                "DELIVERED_LISTS_ARE_IMMUTABLE_SNAPSHOTS",
                "RETRY_SAME_PRESCRIPTION_RETURN_SAME_LIST_NO_NEW_LEDGER",
            ],
        }

    def load_group_popularity_file(self, path: str | Path) -> GroupPopularityEpoch:
        with Path(path).open("r", encoding="utf-8") as handle:
            doc = json.load(handle)
        signals = tuple(GroupPopularitySignal.from_dict(item) for item in doc.get("signals", []))
        content_hash = canonical_sha256(
            {
                "epoch_id": doc.get("popularity_epoch_id"),
                "published_at": doc.get("published_at"),
                "signals": [s.to_dict() for s in signals],
            }
        )
        epoch = GroupPopularityEpoch.from_dict({**doc, "content_hash": content_hash})
        epoch = replace(epoch, signals=signals, content_hash=content_hash)
        self._state.replace_group_popularity_epoch(epoch)
        return epoch

    def load_repurchase_seed_file(self, path: str | Path) -> tuple[int, int]:
        with Path(path).open("r", encoding="utf-8") as handle:
            doc = json.load(handle)
        records = [ClinicRepurchaseRecord.from_dict(item) for item in doc.get("records", [])]
        return self._state.insert_repurchase_records(records)

    def ingest_repurchase_records(
        self,
        records: Sequence[dict[str, Any] | ClinicRepurchaseRecord],
        *,
        ingested_at: str | None = None,
        source_batch: str | None = None,
    ) -> dict[str, Any]:
        """Ingest campus repurchase records (late backfill safe; record_id idempotent)."""
        parsed: list[ClinicRepurchaseRecord] = []
        fallback_ingest = ingested_at or _now_iso()
        for raw in records:
            if isinstance(raw, ClinicRepurchaseRecord):
                rec = raw
                if not rec.ingested_at:
                    rec = replace(rec, ingested_at=fallback_ingest)
            else:
                payload = dict(raw)
                if not payload.get("ingested_at"):
                    payload["ingested_at"] = fallback_ingest
                if source_batch and not payload.get("source_batch"):
                    payload["source_batch"] = source_batch
                rec = ClinicRepurchaseRecord.from_dict(payload)
            parsed.append(rec)
        inserted, skipped = self._state.insert_repurchase_records(parsed)
        return {
            "ingested": inserted,
            "skipped_duplicate_record_id": skipped,
            "accepted_records": len(parsed),
            "total_stored_records": self._state.count_repurchase_records(),
        }

    def resolve_mode(
        self,
        clinic_id: str,
        species: str,
        at: str | None = None,
    ) -> SourceModeDecision:
        records = self._state.list_repurchase_records(clinic_id, species, ingested_before=at)
        return resolve_source_mode(clinic_id, species, records, self._cfg)

    def get_delivery(self, prescription_id: str) -> dict[str, Any] | None:
        return self._state.get_snapshot(prescription_id)

    # -- delivery -------------------------------------------------------------

    def deliver(
        self,
        request: PrescriptionRequest,
        *,
        delivered_at: str | None = None,
    ) -> FirstVisitRecommendation:
        """Deliver (or idempotently replay) the compliant source-annotated list for a prescription."""
        # 1) Idempotency: same prescription_id always returns the frozen delivered list.
        stored = self._state.get_snapshot(request.prescription_id)
        if stored is not None:
            replayed = FirstVisitRecommendation.from_dict(stored)
            replay_rec = replace(
                replayed,
                replay=True,
                delivery_status="IDEMPOTENT_REPLAY",
                cache_status="PRESCRIPTION_SNAPSHOT_HIT",
            )
            self._state.add_delivery_event(
                request.prescription_id,
                "RETRY_REPLAY",
                _now_iso(),
                {"snapshot_hash": replayed.snapshot_hash, "query_id": request.query.query_id},
            )
            return replay_rec

        ts = delivered_at or request.submitted_at or _now_iso()
        query = request.query
        clinic_id = request.clinic_id

        # 2) Mode resolution against records visible at submission time (late backfill cut-off).
        visible_records = self._state.list_repurchase_records(
            clinic_id, query.species, ingested_before=request.submitted_at
        )
        mode_decision = resolve_source_mode(clinic_id, query.species, visible_records, self._cfg)
        popularity_epoch = self._state.get_active_group_popularity()

        # 3) Run the existing M1..M6 clinical+compliance pipeline for the query.
        clinical_assembled = self._assembler.assemble(query=query)

        # 4) OOD abstention: freeze an empty-list snapshot and one conservation ledger row.
        if clinical_assembled.ood_rejected:
            return self._deliver_ood(
                request=request,
                ts=ts,
                mode_decision=mode_decision,
                popularity_epoch=popularity_epoch,
                clinical_assembled=clinical_assembled,
            )

        # 5) Clinical-only evidence grading over every species-catalog diet.
        evidence_map = self._recall.clinical_evidence_map(query)
        peak_bm25 = max((float(item[0]) for item in evidence_map.values()), default=0.0)
        diets_by_sku = {d.sku_id: d for d in self._recall.list_diets()}
        own_aggs = (
            aggregate_own_by_sku(visible_records, query, diets_by_sku, self._cfg)
            if mode_decision.mode == "OWN_CLINIC_REPURCHASE"
            else {}
        )
        group_by_sku = (
            {s.sku_id: s for s in popularity_epoch.signals_for(query.species)}
            if popularity_epoch is not None
            else {}
        )

        gate_candidates: list[GateCandidate] = []
        blocked_notices: list[BlockedOfferNotice] = list(clinical_assembled.blocked_items)
        clinical_universe: set[str] = set()

        for offer in clinical_assembled.compliant_offers:
            clinical_universe.add(offer.sku_id)
            bm25_raw, matched, cosine = evidence_map.get(offer.sku_id, (0.0, (), 0.0))
            grade = grade_clinical(bm25_raw, matched, cosine, peak_bm25, self._cfg)
            diet = diets_by_sku.get(offer.sku_id)
            if diet is None:
                continue
            gate_candidates.append(
                GateCandidate(
                    sku_id=offer.sku_id,
                    diet=diet,
                    offer=offer,
                    fused_score=offer.fused_score,
                    calibrated_prob=offer.calibrated_prob,
                    bm25_raw=bm25_raw,
                    matched_symptoms=tuple(matched),
                    nutrient_cosine=cosine,
                    grade=grade,
                    group_signal=group_by_sku.get(offer.sku_id),
                    own_aggregate=own_aggs.get(offer.sku_id),
                    pool_origin="clinical_pipeline",
                )
            )
        for blk in clinical_assembled.blocked_items:
            clinical_universe.add(blk.sku_id)

        # 6) Bring in behavioral-pool SKUs absent from the clinical pipeline union and gate them.
        extra_pool = self._candidate_pool_extras(
            request=request,
            mode=mode_decision.mode,
            popularity_epoch=popularity_epoch,
            own_aggs=own_aggs,
            group_by_sku=group_by_sku,
            clinical_universe=clinical_universe,
            evidence_map=evidence_map,
            peak_bm25=peak_bm25,
            diets_by_sku=diets_by_sku,
            blocked_notices=blocked_notices,
        )
        gate_candidates.extend(extra_pool)

        # 7) Apply the codified policy.
        selection = select_first_visit(
            request=request,
            cfg=self._cfg,
            mode_decision=mode_decision,
            gate_candidates=gate_candidates,
            popularity_epoch=popularity_epoch,
        )

        # 8) Build provenance-annotated delivered offers.
        offers: list[RecommendedOffer] = []
        for rank, slot in enumerate(selection.selected, start=1):
            sources = build_evidence_sources(
                slot,
                mode=mode_decision.mode,
                popularity_epoch_dict=popularity_epoch.to_dict() if popularity_epoch else None,
            )
            note = build_offer_note_zh(slot, mode=mode_decision.mode)
            comp = slot.candidate.offer
            vet_review = bool(comp.requires_vet_rx) or slot.role == "GROUP_POPULARITY_SUPPLEMENT"
            behavior_signal: dict[str, Any] = {}
            if mode_decision.mode == "GROUP_SHARED_FIRST_VISIT" and slot.candidate.group_signal is not None:
                sig = slot.candidate.group_signal
                behavior_signal = {
                    "signal_kind": "group_shared_popularity",
                    "epoch_id": popularity_epoch.epoch_id if popularity_epoch else None,
                    "group_repurchase_count": sig.group_repurchase_count,
                    "group_order_count": sig.group_order_count,
                    "active_campus_count": sig.active_campus_count,
                    "popularity_rank": sig.popularity_rank,
                    "role": "coverage_supplement_capped",
                }
            elif mode_decision.mode == "OWN_CLINIC_REPURCHASE" and slot.candidate.own_aggregate is not None:
                agg = slot.candidate.own_aggregate
                behavior_signal = {
                    "signal_kind": "own_clinic_repurchase",
                    "clinic_id": agg.clinic_id,
                    "total_repurchase_count": agg.total_repurchase_count,
                    "total_order_count": agg.total_order_count,
                    "record_count": agg.record_count,
                    "source_batches": list(agg.source_batches),
                    "event_window": [agg.event_window_start, agg.event_window_end],
                    "affinity": round(agg.affinity, 6),
                    "role": "ranking_signal_after_maturity",
                }
            compliance = {
                "permit_decision": comp.permit_decision,
                "winning_permit_id": comp.winning_permit_id,
                "requires_vet_rx": comp.requires_vet_rx,
                "quarantine_epoch_id": comp.quarantine_epoch_id,
                "allocated_units": comp.allocated_units,
                "allocations": list(comp.allocations),
            }
            offers.append(
                RecommendedOffer(
                    rank=rank,
                    sku_id=slot.candidate.sku_id,
                    diet_name=slot.candidate.diet.name,
                    source_role=slot.role,
                    selection_block=slot.block,
                    clinical_tier=slot.candidate.grade.tier,
                    clinical_score=slot.candidate.grade.clinical_score,
                    bm25_raw_score=slot.candidate.bm25_raw,
                    nutrient_cosine=slot.candidate.nutrient_cosine,
                    matched_symptoms=tuple(slot.candidate.matched_symptoms),
                    policy_rank_score=slot.policy_rank_score,
                    fused_score=slot.candidate.fused_score,
                    calibrated_prob=slot.candidate.calibrated_prob,
                    behavior_signal=behavior_signal,
                    evidence_sources=sources,
                    compliance=compliance,
                    vet_review_required=vet_review,
                    source_note_zh=note,
                )
            )

        # 9) One conservation reconciliation ledger row for this prescription (deterministic run id).
        unified_compliant: list[CompliantDietOffer] = []
        for rank, cand in enumerate(selection.ordered_passed, start=1):
            o = cand.offer
            unified_compliant.append(
                CompliantDietOffer(
                    rank=rank,
                    sku_id=o.sku_id,
                    diet_name=o.diet_name,
                    fused_score=o.fused_score,
                    calibrated_prob=o.calibrated_prob,
                    permit_decision=o.permit_decision,
                    winning_permit_id=o.winning_permit_id,
                    requires_vet_rx=o.requires_vet_rx,
                    quarantine_epoch_id=o.quarantine_epoch_id,
                    allocated_units=o.allocated_units,
                    allocations=o.allocations,
                )
            )
        unified = AssembledOfferResult(
            run_id=f"fv-ledger-{request.prescription_id}",
            query_id=query.query_id,
            status_code="OK" if unified_compliant or blocked_notices else "ZERO_HITS",
            cache_status="FIRST_VISIT_POLICY_DELIVERED",
            composite_version_hash=clinical_assembled.composite_version_hash,
            permit_epoch_id=clinical_assembled.permit_epoch_id,
            permit_epoch_hash=clinical_assembled.permit_epoch_hash,
            quarantine_epoch_id=clinical_assembled.quarantine_epoch_id,
            quarantine_epoch_hash=clinical_assembled.quarantine_epoch_hash,
            ood_rejected=False,
            ood_reason="",
            recalled_count=len(unified_compliant) + len(blocked_notices),
            compliant_offers=tuple(unified_compliant),
            blocked_items=tuple(blocked_notices),
            recall_eval=clinical_assembled.recall_eval,
        )
        audit_report = self._audit.reconcile_and_record(unified)
        audit_info = {
            "ledger_run_id": audit_report.run_id,
            "ledger_hash": audit_report.ledger_hash,
            "conserved": audit_report.conserved,
            "recalled_count": audit_report.conservation.recalled_count,
            "compliant_count": audit_report.conservation.compliant_count,
            "blocked_count": audit_report.conservation.blocked_count,
        }

        input_state_hash = canonical_sha256(
            {
                "policy_hash": self._policy_hash,
                "request": request.to_dict(),
                "mode": mode_decision.mode,
                "mode_reason_code": mode_decision.reason_code,
                "mode_metrics": mode_decision.metrics,
                "own_snapshot_hash": mode_decision.own_snapshot_hash,
                "visible_record_ids": sorted(r.record_id for r in visible_records),
                "group_epoch_id": popularity_epoch.epoch_id if popularity_epoch else None,
                "group_content_hash": popularity_epoch.content_hash if popularity_epoch else None,
                "permit_epoch_hash": clinical_assembled.permit_epoch_hash,
                "quarantine_epoch_hash": clinical_assembled.quarantine_epoch_hash,
                "composite_version_hash": clinical_assembled.composite_version_hash,
            }
        )

        rec = FirstVisitRecommendation(
            prescription_id=request.prescription_id,
            clinic_id=clinic_id,
            query_id=query.query_id,
            species=query.species,
            patient_label=request.patient_label,
            submitted_at=request.submitted_at,
            delivered_at=ts,
            delivery_status="DELIVERED",
            replay=False,
            cache_status="FIRST_VISIT_COMPUTED",
            policy_version=self._cfg.policy_version,
            policy_hash=self._policy_hash,
            source_mode=mode_decision.mode,
            mode_decision=mode_decision.to_dict(),
            popularity_epoch=popularity_epoch.to_dict() if popularity_epoch else None,
            input_state_hash=input_state_hash,
            snapshot_hash="",
            list_size_target=self._cfg.list_size_target,
            offers=tuple(offers),
            screening=selection.screening,
            blocked_items=tuple(b.to_dict() for b in blocked_notices),
            funnel=selection.funnel,
            audit=audit_info,
            compliance_epochs={
                "permit_epoch_id": clinical_assembled.permit_epoch_id,
                "permit_epoch_hash": clinical_assembled.permit_epoch_hash,
                "quarantine_epoch_id": clinical_assembled.quarantine_epoch_id,
                "quarantine_epoch_hash": clinical_assembled.quarantine_epoch_hash,
            },
            source_statement_zh="",
        )
        snapshot_hash = canonical_sha256(
            {
                "prescription_id": rec.prescription_id,
                "clinic_id": rec.clinic_id,
                "query_id": rec.query_id,
                "species": rec.species,
                "source_mode": rec.source_mode,
                "policy_version": rec.policy_version,
                "input_state_hash": rec.input_state_hash,
                "offers": [o.to_dict() for o in rec.offers],
                "screening": [s.to_dict() for s in rec.screening],
                "blocked_items": list(rec.blocked_items),
                "funnel": rec.funnel,
                "audit": rec.audit,
            }
        )
        rec = replace(rec, snapshot_hash=snapshot_hash)
        statement = build_source_statement_zh(rec)
        rec = replace(rec, source_statement_zh=statement)

        inserted = self._state.save_snapshot(
            prescription_id=rec.prescription_id,
            clinic_id=rec.clinic_id,
            species=rec.species,
            source_mode=rec.source_mode,
            snapshot_hash=rec.snapshot_hash,
            input_state_hash=rec.input_state_hash,
            ledger_run_id=rec.audit.get("ledger_run_id"),
            ledger_hash=rec.audit.get("ledger_hash"),
            payload=rec.to_dict(),
            delivered_at=rec.delivered_at,
            created_at=_now_iso(),
        )
        if not inserted:
            # A concurrent identical prescription delivery won the insert; return its frozen list.
            winner = self._state.get_snapshot(request.prescription_id)
            if winner is not None:
                winner_rec = FirstVisitRecommendation.from_dict(winner)
                replay_rec = replace(
                    winner_rec,
                    replay=True,
                    delivery_status="IDEMPOTENT_REPLAY",
                    cache_status="PRESCRIPTION_SNAPSHOT_HIT",
                )
                self._state.add_delivery_event(
                    request.prescription_id,
                    "RETRY_REPLAY",
                    _now_iso(),
                    {"snapshot_hash": winner_rec.snapshot_hash, "concurrent_race": True},
                )
                return replay_rec
        self._state.add_delivery_event(
            rec.prescription_id,
            "DELIVER",
            _now_iso(),
            {"snapshot_hash": rec.snapshot_hash, "source_mode": rec.source_mode,
             "offer_count": len(rec.offers)},
        )
        return rec

    def _candidate_pool_extras(
        self,
        *,
        request: PrescriptionRequest,
        mode: str,
        popularity_epoch: GroupPopularityEpoch | None,
        own_aggs: dict[str, Any],
        group_by_sku: dict[str, GroupPopularitySignal],
        clinical_universe: set[str],
        evidence_map: dict[str, tuple[float, tuple[str, ...], float]],
        peak_bm25: float,
        diets_by_sku: dict[str, Any],
        blocked_notices: list[BlockedOfferNotice],
    ) -> list[GateCandidate]:
        """Gate behavioral-pool SKUs that the clinical M1/M2 union did not surface."""
        extras: list[GateCandidate] = []
        query = request.query
        pool_skus: list[tuple[str, str]] = []
        if mode == "GROUP_SHARED_FIRST_VISIT" and popularity_epoch is not None:
            for sig in popularity_epoch.signals_for(query.species)[: self._cfg.group_pool_size]:
                if sig.sku_id not in clinical_universe and sig.sku_id not in {s for s, _ in pool_skus}:
                    pool_skus.append((sig.sku_id, "group_pool"))
        elif mode == "OWN_CLINIC_REPURCHASE":
            for sku_id in list(own_aggs.keys())[: self._cfg.own_pool_size]:
                if sku_id not in clinical_universe and sku_id not in {s for s, _ in pool_skus}:
                    pool_skus.append((sku_id, "own_pool"))

        active_q_epoch = self._quarantine.get_active_epoch()
        for sku_id, origin in pool_skus:
            diet = diets_by_sku.get(sku_id)
            if diet is None:
                blocked_notices.append(
                    BlockedOfferNotice(
                        sku_id=sku_id,
                        diet_name=sku_id,
                        fused_score=0.0,
                        block_stage="CATALOG_GATE",
                        block_code="NO_CATALOG_RECORD",
                        reason="热度/复购池引用的 SKU 不在处方粮目录中",
                        details={"pool_origin": origin},
                    )
                )
                continue
            adjudication = self._permit.adjudicate(
                sku_id=sku_id, species=query.species, eval_timestamp=query.eval_timestamp
            )
            if not adjudication.allowed:
                blocked_notices.append(
                    BlockedOfferNotice(
                        sku_id=sku_id,
                        diet_name=diet.name,
                        fused_score=0.0,
                        block_stage="PERMIT_GATE",
                        block_code=adjudication.decision_code,
                        reason=adjudication.reason,
                        details={
                            "winning_permit_id": adjudication.winning_permit_id,
                            "pool_origin": origin,
                        },
                    )
                )
                continue
            lots = [WarehouseLotSpec.from_dict(lot) for lot in diet.warehouse_lots]
            plan = self._warehouse.evaluate_and_allocate(
                sku_id=sku_id,
                lots=lots,
                destination_region=query.destination_region,
                species=query.species,
                protein_sources=diet.protein_sources,
                requested_units=query.requested_units,
                eval_timestamp=query.eval_timestamp,
                run_id=f"fv-{request.prescription_id}-{sku_id}",
                epoch_override=active_q_epoch,
            )
            if not plan.fulfillable:
                block_codes = [blk.block_code for blk in plan.blocked_lots]
                blocked_notices.append(
                    BlockedOfferNotice(
                        sku_id=sku_id,
                        diet_name=diet.name,
                        fused_score=0.0,
                        block_stage="QUARANTINE_OR_LOT_GATE",
                        block_code=block_codes[0] if block_codes else "NO_ELIGIBLE_DEPOT",
                        reason="；".join(f"{b.depot_id}:{b.reason}" for b in plan.blocked_lots) or "无可用仓批",
                        details={"pool_origin": origin, "blocked_lots": [b.to_dict() for b in plan.blocked_lots]},
                    )
                )
                continue
            bm25_raw, matched, cosine = evidence_map.get(sku_id, (0.0, (), 0.0))
            grade = grade_clinical(bm25_raw, matched, cosine, peak_bm25, self._cfg)
            offer = CompliantDietOffer(
                rank=0,
                sku_id=sku_id,
                diet_name=diet.name,
                fused_score=0.0,
                calibrated_prob=0.0,
                permit_decision=adjudication.decision_code,
                winning_permit_id=adjudication.winning_permit_id,
                requires_vet_rx=adjudication.requires_vet_rx,
                quarantine_epoch_id=plan.quarantine_epoch_id,
                allocated_units=plan.allocated_total,
                allocations=tuple(line.to_dict() for line in plan.allocations),
            )
            extras.append(
                GateCandidate(
                    sku_id=sku_id,
                    diet=diet,
                    offer=offer,
                    fused_score=0.0,
                    calibrated_prob=0.0,
                    bm25_raw=bm25_raw,
                    matched_symptoms=tuple(matched),
                    nutrient_cosine=cosine,
                    grade=grade,
                    group_signal=group_by_sku.get(sku_id),
                    own_aggregate=own_aggs.get(sku_id),
                    pool_origin=origin,
                )
            )
        return extras

    def _deliver_ood(
        self,
        *,
        request: PrescriptionRequest,
        ts: str,
        mode_decision: SourceModeDecision,
        popularity_epoch: GroupPopularityEpoch | None,
        clinical_assembled: AssembledOfferResult,
    ) -> FirstVisitRecommendation:
        """Freeze an empty OOD-rejected list with one ledger row; retries still replay it."""
        query = request.query
        unified = replace(
            clinical_assembled,
            run_id=f"fv-ledger-{request.prescription_id}",
            cache_status="FIRST_VISIT_OOD_ABSTAIN",
        )
        audit_report = self._audit.reconcile_and_record(unified)
        audit_info = {
            "ledger_run_id": audit_report.run_id,
            "ledger_hash": audit_report.ledger_hash,
            "conserved": audit_report.conserved,
            "recalled_count": 0,
            "compliant_count": 0,
            "blocked_count": 0,
        }
        input_state_hash = canonical_sha256(
            {
                "policy_hash": self._policy_hash,
                "request": request.to_dict(),
                "mode": mode_decision.mode,
                "ood_reason": clinical_assembled.ood_reason,
                "permit_epoch_hash": clinical_assembled.permit_epoch_hash,
                "quarantine_epoch_hash": clinical_assembled.quarantine_epoch_hash,
            }
        )
        screening = (
            PolicyScreeningItem(
                sku_id="*",
                diet_name="OOD 拒识",
                decision_code="FV_OOD_ABSTAIN",
                reason_zh=f"查询触发分布外拒识：{clinical_assembled.ood_reason}；系统按安全约定清空放行列表。",
                clinical_tier="NO_CLINICAL_TRACE",
                clinical_score=0.0,
                detail={"ood_reason": clinical_assembled.ood_reason},
            ),
        )
        rec = FirstVisitRecommendation(
            prescription_id=request.prescription_id,
            clinic_id=request.clinic_id,
            query_id=query.query_id,
            species=query.species,
            patient_label=request.patient_label,
            submitted_at=request.submitted_at,
            delivered_at=ts,
            delivery_status="DELIVERED",
            replay=False,
            cache_status="FIRST_VISIT_OOD_ABSTAIN",
            policy_version=self._cfg.policy_version,
            policy_hash=self._policy_hash,
            source_mode=mode_decision.mode,
            mode_decision=mode_decision.to_dict(),
            popularity_epoch=popularity_epoch.to_dict() if popularity_epoch else None,
            input_state_hash=input_state_hash,
            snapshot_hash="",
            list_size_target=self._cfg.list_size_target,
            offers=(),
            screening=screening,
            blocked_items=(),
            funnel={"gate_passed": 0, "policy_selected": 0, "policy_screened": 1},
            audit=audit_info,
            compliance_epochs={
                "permit_epoch_id": clinical_assembled.permit_epoch_id,
                "quarantine_epoch_id": clinical_assembled.quarantine_epoch_id,
            },
            source_statement_zh="",
        )
        snapshot_hash = canonical_sha256(
            {
                "prescription_id": rec.prescription_id,
                "snapshot": "OOD_REJECTED",
                "input_state_hash": rec.input_state_hash,
                "screening": [s.to_dict() for s in rec.screening],
                "audit": rec.audit,
            }
        )
        rec = replace(rec, snapshot_hash=snapshot_hash)
        rec = replace(rec, source_statement_zh=build_source_statement_zh(rec))
        inserted = self._state.save_snapshot(
            prescription_id=rec.prescription_id,
            clinic_id=rec.clinic_id,
            species=rec.species,
            source_mode=rec.source_mode,
            snapshot_hash=rec.snapshot_hash,
            input_state_hash=rec.input_state_hash,
            ledger_run_id=rec.audit.get("ledger_run_id"),
            ledger_hash=rec.audit.get("ledger_hash"),
            payload=rec.to_dict(),
            delivered_at=rec.delivered_at,
            created_at=_now_iso(),
        )
        if not inserted:
            winner = self._state.get_snapshot(request.prescription_id)
            if winner is not None:
                winner_rec = FirstVisitRecommendation.from_dict(winner)
                return replace(
                    winner_rec,
                    replay=True,
                    delivery_status="IDEMPOTENT_REPLAY",
                    cache_status="PRESCRIPTION_SNAPSHOT_HIT",
                )
        self._state.add_delivery_event(
            rec.prescription_id, "DELIVER", _now_iso(),
            {"snapshot_hash": rec.snapshot_hash, "ood": True},
        )
        return rec

    # -- export ---------------------------------------------------------------

    def export_recommendation_json(self, rec: FirstVisitRecommendation, export_path: str | Path) -> str:
        return atomic_write_json(export_path, rec.to_dict())

    def render_markdown(self, rec: FirstVisitRecommendation) -> str:
        return render_recommendation_markdown(rec)
