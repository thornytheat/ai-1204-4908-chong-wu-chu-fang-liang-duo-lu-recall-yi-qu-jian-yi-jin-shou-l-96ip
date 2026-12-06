"""Tests for M8 first-visit source governance: popularity role caps, mode switch,
late-backfill immutability, prescription idempotency, HTTP routes, and CLI artifacts."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pet_rx_recall.api import PetRxRuntime, dispatch
from pet_rx_recall.cli import main as cli_main
from pet_rx_recall.first_visit_sourcing.contracts import (
    MODE_GROUP_SHARED_FIRST_VISIT,
    MODE_OWN_CLINIC_REPURCHASE,
    REASON_CAP_SUPPLEMENT_SLOTS,
    REASON_EXCLUDED_NO_TRACE,
    FirstVisitPolicyConfig,
    PrescriptionRequest,
    SourceModeDecision,
    ClinicRepurchaseRecord,
    GroupPopularitySignal,
    OwnRepurchaseAggregate,
)
from pet_rx_recall.first_visit_sourcing.policy import (
    EvidenceGrade,
    GateCandidate,
    resolve_source_mode,
    select_first_visit,
)
from pet_rx_recall.pet_offer_assembler.contracts import CompliantDietOffer
from pet_rx_recall.symptom_channel_recall.contracts import PetDietRecord, PetSymptomQuery

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"
CLINIC = "CLINIC-NEW-01"
RAB_REQ_DOC = json.loads((DATA_DIR / "first_visit_prescriptions.json").read_text(encoding="utf-8"))
RAB_REQUESTS = [PrescriptionRequest.from_dict(item) for item in RAB_REQ_DOC["prescriptions"]]
BACKFILL_RECORDS = json.loads(
    (DATA_DIR / "clinic_repurchase_backfill_lagomorph.json").read_text(encoding="utf-8")
)["records"]


def _rabbit_query(**overrides) -> PetSymptomQuery:
    base = dict(
        query_id="Q-TEST-LAG",
        species="lagomorph",
        weight_kg=2.3,
        weight_tier="small",
        symptoms=("polydipsia", "polyuria", "elevated_creatinine", "renal", "kidney", "low_phosphorus", "weight_loss"),
        target_nutrients={"low_phosphorus": 0.95, "restricted_protein": 0.85, "omega3_epa_dha": 0.78},
        destination_region="CN-310000",
        requested_units=6,
        eval_timestamp="2026-12-06T08:30:00Z",
    )
    base.update(overrides)
    return PetSymptomQuery(**base)


class TestFirstVisitScenarioIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = PetRxRuntime.bootstrap(db_path=":memory:")
        self.svc = self.runtime.first_visit_svc
        self.req1, self.req2, self.req3 = RAB_REQUESTS

    def tearDown(self) -> None:
        self.runtime.close()

    def test_seed_data_makes_canine_mature_but_lagomorph_cold(self) -> None:
        canine = self.svc.resolve_mode(CLINIC, "canine", at="2026-12-06T08:00:00Z")
        rabbit = self.svc.resolve_mode(CLINIC, "lagomorph", at="2026-12-06T08:00:00Z")
        self.assertEqual(canine.mode, MODE_OWN_CLINIC_REPURCHASE)
        self.assertTrue(canine.mature)
        self.assertEqual(rabbit.mode, MODE_GROUP_SHARED_FIRST_VISIT)
        self.assertFalse(rabbit.mature)
        self.assertEqual(rabbit.metrics["visible_records"], 0)

    def test_first_visit_group_policy_anchors_first_capped_supplement_and_hard_excludes_heat_only(self) -> None:
        rec = self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        self.assertEqual(rec.source_mode, MODE_GROUP_SHARED_FIRST_VISIT)
        self.assertFalse(rec.replay)
        skus = [o.sku_id for o in rec.offers]
        self.assertEqual(
            skus,
            ["RX-LAG-RENAL-01", "RX-LAG-RENAL-WET", "RX-LAG-URINARY-01", "RX-LAG-GI-FIBER-01"],
        )
        roles = {o.sku_id: o.source_role for o in rec.offers}
        self.assertEqual(roles["RX-LAG-RENAL-01"], "CLINICAL_ANCHOR")
        self.assertEqual(roles["RX-LAG-RENAL-WET"], "CLINICAL_ANCHOR")
        self.assertEqual(roles["RX-LAG-URINARY-01"], "CLINICAL_ANCHOR")
        supplement = next(o for o in rec.offers if o.sku_id == "RX-LAG-GI-FIBER-01")
        self.assertEqual(supplement.source_role, "GROUP_POPULARITY_SUPPLEMENT")
        self.assertEqual(supplement.clinical_tier, "WEAK_CLINICAL_UNCERTAIN")
        self.assertTrue(supplement.vet_review_required)
        # Structural ordering: every clinical anchor precedes every popularity supplement.
        last_anchor_rank = max(o.rank for o in rec.offers if o.source_role == "CLINICAL_ANCHOR")
        first_supp_rank = min(
            o.rank for o in rec.offers if o.source_role == "GROUP_POPULARITY_SUPPLEMENT"
        )
        self.assertLess(last_anchor_rank, first_supp_rank)
        # The chain-wide #1 rabbit heat SKU (dental) has zero clinical trace and is excluded.
        screening_codes = {item.sku_id: item.decision_code for item in rec.screening}
        self.assertEqual(
            screening_codes["RX-LAG-DENTAL-01"], REASON_EXCLUDED_NO_TRACE
        )
        dental_detail = next(i for i in rec.screening if i.sku_id == "RX-LAG-DENTAL-01")
        self.assertEqual(dental_detail.detail["group_repurchase_count"], 1280)
        # Every delivered offer carries clinical + behavioral + compliance provenance.
        for offer in rec.offers:
            types = {src["source_type"] for src in offer.evidence_sources}
            self.assertIn("clinical_symptom_bm25", types)
            self.assertIn("clinical_nutrient_semantic", types)
            self.assertIn("group_shared_popularity", types)
            self.assertIn("compliance_gate", types)
            self.assertTrue(offer.source_note_zh)
            self.assertTrue(offer.compliance["allocations"])
        # Conservation ledger recorded exactly once and conserved.
        self.assertTrue(rec.audit["conserved"])
        self.assertEqual(rec.audit["recalled_count"], rec.audit["compliant_count"] + rec.audit["blocked_count"])
        self.assertEqual(self.svc.state_store.count_audit_ledger_rows(), 1)
        self.assertIsNotNone(self.svc.get_delivery(self.req1.prescription_id))

    def test_retry_same_prescription_returns_identical_snapshot_without_new_ledger(self) -> None:
        first = self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        ledger_after_first = self.svc.state_store.count_audit_ledger_rows()
        retry = self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        self.assertTrue(retry.replay)
        self.assertEqual(retry.delivery_status, "IDEMPOTENT_REPLAY")
        self.assertEqual(retry.cache_status, "PRESCRIPTION_SNAPSHOT_HIT")
        self.assertEqual(retry.snapshot_hash, first.snapshot_hash)
        self.assertEqual(
            [o.to_dict() for o in retry.offers], [o.to_dict() for o in first.offers]
        )
        self.assertEqual(
            [s.to_dict() for s in retry.screening], [s.to_dict() for s in first.screening]
        )
        self.assertEqual(self.svc.state_store.count_audit_ledger_rows(), ledger_after_first)
        events = self.svc.state_store.list_delivery_events(self.req1.prescription_id)
        self.assertEqual([e["event_type"] for e in events], ["DELIVER", "RETRY_REPLAY"])

    def test_late_backfill_only_affects_future_new_orders(self) -> None:
        first = self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        # Late backfill arrives after delivery (records carry older event_time, 09:30 ingestion).
        ingest = self.svc.ingest_repurchase_records(BACKFILL_RECORDS)
        self.assertEqual(ingest["ingested"], 4)
        snapshot = self.svc.get_delivery(self.req1.prescription_id)
        self.assertEqual(snapshot["_stored_snapshot_hash"], first.snapshot_hash)
        self.assertEqual([o["sku_id"] for o in snapshot["offers"]], [o.sku_id for o in first.offers])
        # Retry after backfill still replays the frozen list and adds no ledger row.
        retry = self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        self.assertEqual(retry.snapshot_hash, first.snapshot_hash)
        self.assertTrue(retry.replay)
        self.assertEqual(self.svc.state_store.count_audit_ledger_rows(), 1)
        # The next NEW prescription at 10:00 resolves to own-clinic repurchase.
        second = self.svc.deliver(self.req2, delivered_at=self.req2.submitted_at)
        self.assertEqual(second.source_mode, MODE_OWN_CLINIC_REPURCHASE)
        self.assertEqual(second.mode_decision["reason_code"], "FV_MODE_OWN_REPURCHASE_MATURE")
        self.assertEqual(second.mode_decision["metrics"]["distinct_skus"], 4)
        self.assertTrue(all(o.source_role == "OWN_CLINIC_REPURCHASE" for o in second.offers))
        self.assertTrue(
            all(o.behavior_signal["signal_kind"] == "own_clinic_repurchase" for o in second.offers)
        )
        batches = {
            tuple(o.behavior_signal["source_batches"]) for o in second.offers
        }
        self.assertIn(("BF-LAG-20261206-01",), batches)
        self.assertEqual(self.svc.state_store.count_audit_ledger_rows(), 2)

    def test_urinary_new_order_own_repurchase_ranks_campus_frequent_sku_first(self) -> None:
        self.svc.deliver(self.req1, delivered_at=self.req1.submitted_at)
        self.svc.ingest_repurchase_records(BACKFILL_RECORDS)
        urinary = self.svc.deliver(self.req3, delivered_at=self.req3.submitted_at)
        self.assertEqual(urinary.source_mode, MODE_OWN_CLINIC_REPURCHASE)
        self.assertEqual(urinary.offers[0].sku_id, "RX-LAG-URINARY-01")
        self.assertEqual(urinary.offers[0].source_role, "OWN_CLINIC_REPURCHASE")
        self.assertAlmostEqual(
            urinary.offers[0].behavior_signal["total_repurchase_count"], 18
        )
        self.assertTrue(urinary.audit["conserved"])

    def test_ood_prescription_freezes_empty_snapshot_and_replays(self) -> None:
        ood_query = PetSymptomQuery.from_dict(
            json.loads((DATA_DIR / "degraded_scenarios.json").read_text(encoding="utf-8"))[
                "ood_exotic_query"
            ]
        )
        req = PrescriptionRequest(
            prescription_id="RX-FV-OOD-001", clinic_id=CLINIC, query=ood_query,
            submitted_at="2026-12-06T08:00:00Z",
        )
        rec = self.svc.deliver(req)
        self.assertTrue(any(item.decision_code == "FV_OOD_ABSTAIN" for item in rec.screening))
        self.assertEqual(rec.offers, ())
        self.assertTrue(rec.audit["conserved"])
        retry = self.svc.deliver(req)
        self.assertTrue(retry.replay)
        self.assertEqual(retry.snapshot_hash, rec.snapshot_hash)
        self.assertEqual(self.svc.state_store.count_audit_ledger_rows(), 1)


class TestFirstVisitHttpAndPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = PetRxRuntime.bootstrap(db_path=":memory:")

    def tearDown(self) -> None:
        self.runtime.close()

    def test_routes_registered(self) -> None:
        code, body = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(code, 200)
        paths = {item["path"] for item in body["routes"]}
        self.assertIn("/api/first-visit/policy", paths)
        self.assertIn("/api/first-visit/prescriptions", paths)
        self.assertIn("/api/first-visit/repurchase/ingest", paths)

    def test_http_deliver_replay_get_and_ingest_flow(self) -> None:
        payload = {
            "prescription_id": "HTTP-RAB-001",
            "clinic_id": CLINIC,
            "submitted_at": "2026-12-06T08:30:00Z",
            "query": {
                "query_id": "Q-HTTP-RAB-1",
                "species": "lagomorph",
                "weight_kg": 2.3,
                "weight_tier": "small",
                "symptoms": ["polydipsia", "polyuria", "elevated_creatinine", "renal", "kidney", "low_phosphorus", "weight_loss"],
                "target_nutrients": {"low_phosphorus": 0.95, "restricted_protein": 0.85, "omega3_epa_dha": 0.78},
                "destination_region": "CN-310000",
                "requested_units": 6,
                "eval_timestamp": "2026-12-06T08:30:00Z",
            },
        }
        code1, r1 = dispatch("POST", "/api/first-visit/prescriptions", payload=payload, runtime=self.runtime)
        self.assertEqual(code1, 200)
        self.assertEqual(r1["source_mode"], MODE_GROUP_SHARED_FIRST_VISIT)
        self.assertEqual([o["sku_id"] for o in r1["offers"]],
                         ["RX-LAG-RENAL-01", "RX-LAG-RENAL-WET", "RX-LAG-URINARY-01", "RX-LAG-GI-FIBER-01"])

        code2, r2 = dispatch("POST", "/api/first-visit/prescriptions", payload=payload, runtime=self.runtime)
        self.assertEqual(code2, 200)
        self.assertTrue(r2["replay"])
        self.assertEqual(r2["snapshot_hash"], r1["snapshot_hash"])

        code3, r3 = dispatch(
            "GET", "/api/first-visit/prescriptions/HTTP-RAB-001", runtime=self.runtime
        )
        self.assertEqual(code3, 200)
        self.assertEqual(r3["snapshot_hash"], r1["snapshot_hash"])

        code4, r4 = dispatch(
            "GET", "/api/first-visit/prescriptions/MISSING", runtime=self.runtime
        )
        self.assertEqual(code4, 404)
        self.assertEqual(r4["error"], "PRESCRIPTION_NOT_FOUND")

        bf = json.loads((DATA_DIR / "clinic_repurchase_backfill_lagomorph.json").read_text(encoding="utf-8"))
        ci, bi = dispatch(
            "POST",
            "/api/first-visit/repurchase/ingest",
            payload={"records": bf["records"]},
            runtime=self.runtime,
        )
        self.assertEqual(ci, 200)
        self.assertEqual(bi["ingested"], 4)

        payload2 = dict(payload)
        payload2["prescription_id"] = "HTTP-RAB-002"
        payload2["submitted_at"] = "2026-12-06T10:00:00Z"
        payload2["query"] = dict(payload["query"], query_id="Q-HTTP-RAB-2",
                                 eval_timestamp="2026-12-06T10:00:00Z")
        c5, r5 = dispatch("POST", "/api/first-visit/prescriptions", payload=payload2, runtime=self.runtime)
        self.assertEqual(c5, 200)
        self.assertEqual(r5["source_mode"], MODE_OWN_CLINIC_REPURCHASE)
        self.assertEqual(self.runtime.first_visit_svc.state_store.count_audit_ledger_rows(), 2)

        cp, bp = dispatch(
            "GET", f"/api/first-visit/policy?clinic_id={CLINIC}&species=lagomorph&at=2026-12-06T10:00:00Z",
            runtime=self.runtime,
        )
        self.assertEqual(cp, 200)
        self.assertEqual(bp["mode_decision"]["mode"], MODE_OWN_CLINIC_REPURCHASE)

    def test_snapshot_and_ledger_survive_runtime_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "campus.sqlite3"
            rt1 = PetRxRuntime.bootstrap(db_path=db_path, data_dir=DATA_DIR)
            req = RAB_REQUESTS[0]
            rec1 = rt1.first_visit_svc.deliver(req, delivered_at=req.submitted_at)
            self.assertEqual(rt1.first_visit_svc.state_store.count_audit_ledger_rows(), 1)
            rt1.close()

            rt2 = PetRxRuntime.bootstrap(db_path=db_path, data_dir=DATA_DIR)
            try:
                fetched = rt2.first_visit_svc.get_delivery(req.prescription_id)
                self.assertIsNotNone(fetched)
                self.assertEqual(fetched["_stored_snapshot_hash"], rec1.snapshot_hash)
                replay = rt2.first_visit_svc.deliver(req, delivered_at=req.submitted_at)
                self.assertTrue(replay.replay)
                self.assertEqual(replay.snapshot_hash, rec1.snapshot_hash)
                self.assertEqual(rt2.first_visit_svc.state_store.count_audit_ledger_rows(), 1)
            finally:
                rt2.close()


class TestFirstVisitPolicyPureRules(unittest.TestCase):
    def _signal(self, sku: str, count: int, rank: int) -> GroupPopularitySignal:
        return GroupPopularitySignal(
            sku_id=sku, species="lagomorph", group_repurchase_count=count,
            group_order_count=count // 2, active_campus_count=20, popularity_rank=rank,
        )

    def _own(self, sku: str, affinity: float) -> OwnRepurchaseAggregate:
        return OwnRepurchaseAggregate(
            clinic_id=CLINIC, species="lagomorph", sku_id=sku,
            total_repurchase_count=10, total_order_count=4, record_count=1,
            source_batches=("B1",), event_window_start="2026-11-01T00:00:00Z",
            event_window_end="2026-11-30T00:00:00Z", affinity=affinity,
        )

    def _candidate(
        self,
        sku: str,
        tier: str,
        score: float,
        *,
        group: GroupPopularitySignal | None = None,
        own: OwnRepurchaseAggregate | None = None,
    ) -> GateCandidate:
        diet = PetDietRecord(
            sku_id=sku, name=sku, species=("lagomorph",), weight_tiers=("small",),
            indications=(), symptom_tokens=(), nutrient_vector={}, protein_sources=(),
            clinic_repurchase_count=0, historical_exposure_pos=1, base_logit=1.0,
        )
        offer = CompliantDietOffer(
            rank=1, sku_id=sku, diet_name=sku, fused_score=0.5, calibrated_prob=0.5,
            permit_decision="APPROVED_ACTIVE", winning_permit_id="P1", requires_vet_rx=False,
            quarantine_epoch_id="Q1", allocated_units=1, allocations=(),
        )
        return GateCandidate(
            sku_id=sku, diet=diet, offer=offer, fused_score=0.5, calibrated_prob=0.5,
            bm25_raw=score, matched_symptoms=(), nutrient_cosine=score,
            grade=EvidenceGrade(tier=tier, clinical_score=score, bm25_norm=score),
            group_signal=group, own_aggregate=own,
        )

    def _group_mode(self) -> SourceModeDecision:
        return SourceModeDecision(
            clinic_id=CLINIC, species="lagomorph", mode=MODE_GROUP_SHARED_FIRST_VISIT,
            mature=False, reason_code="FV_MODE_GROUP_COLD_START", reason_zh="",
            metrics={}, thresholds={}, visible_record_count=0, own_snapshot_hash="h",
        )

    def test_group_caps_supplement_slots_and_keeps_anchors_first(self) -> None:
        cfg = FirstVisitPolicyConfig(
            max_supplement_slots=1, max_share_of_list=0.4,
            list_size_target=10, supplement_min_clinical_score=0.15,
        )
        candidates = [
            self._candidate("A-STRONG", "STRONG_CLINICAL", 0.95),
            self._candidate("B-MODERATE", "MODERATE_CLINICAL", 0.60),
            self._candidate("W-HOT-1", "WEAK_CLINICAL_UNCERTAIN", 0.55,
                            group=self._signal("W-HOT-1", 1000, 1)),
            self._candidate("W-HOT-2", "WEAK_CLINICAL_UNCERTAIN", 0.45,
                            group=self._signal("W-HOT-2", 900, 2)),
            self._candidate("W-HOT-3", "WEAK_CLINICAL_UNCERTAIN", 0.30,
                            group=self._signal("W-HOT-3", 800, 3)),
            self._candidate("D-NO-TRACE", "NO_CLINICAL_TRACE", 0.05,
                            group=self._signal("D-NO-TRACE", 5000, 0)),
        ]
        selection = select_first_visit(
            _RabbitPrescription(), cfg, self._group_mode(), candidates, popularity_epoch=None
        )
        selected_skus = [slot.candidate.sku_id for slot in selection.selected]
        self.assertEqual(selected_skus, ["A-STRONG", "B-MODERATE", "W-HOT-1"])
        codes = {item.sku_id: item.decision_code for item in selection.screening}
        self.assertEqual(codes["W-HOT-2"], REASON_CAP_SUPPLEMENT_SLOTS)
        self.assertEqual(codes["W-HOT-3"], REASON_CAP_SUPPLEMENT_SLOTS)
        self.assertEqual(codes["D-NO-TRACE"], REASON_EXCLUDED_NO_TRACE)
        self.assertEqual(selection.supplement_count, 1)
        # All gate-passed candidates remain represented in ordered_passed for conservation.
        self.assertEqual(len(selection.ordered_passed), len(candidates))

    def test_own_mode_ranks_by_own_repurchase_affinity_over_clinical_score(self) -> None:
        cfg = FirstVisitPolicyConfig(list_size_target=5)
        mode = SourceModeDecision(
            clinic_id=CLINIC, species="lagomorph", mode=MODE_OWN_CLINIC_REPURCHASE,
            mature=True, reason_code="FV_MODE_OWN_REPURCHASE_MATURE", reason_zh="",
            metrics={}, thresholds={}, visible_record_count=3, own_snapshot_hash="h",
        )
        candidates = [
            self._candidate("CLINIC-STRONG-LOW-OWN", "STRONG_CLINICAL", 0.95,
                            own=self._own("CLINIC-STRONG-LOW-OWN", 1.0)),
            self._candidate("CLINIC-MOD-HIGH-OWN", "MODERATE_CLINICAL", 0.55,
                            own=self._own("CLINIC-MOD-HIGH-OWN", 9.5)),
        ]
        selection = select_first_visit(
            _RabbitPrescription(), cfg, mode, candidates, popularity_epoch=None
        )
        self.assertEqual(selection.selected[0].candidate.sku_id, "CLINIC-MOD-HIGH-OWN")
        self.assertEqual(selection.selected[0].role, "OWN_CLINIC_REPURCHASE")
        self.assertEqual(selection.selected[1].candidate.sku_id, "CLINIC-STRONG-LOW-OWN")

    def test_mode_maturity_thresholds_require_all_three_dimensions(self) -> None:
        cfg = FirstVisitPolicyConfig()
        sparse = [
            ClinicRepurchaseRecord("R1", CLINIC, "lagomorph", "S1", 10, 10,
                                  "2026-11-01T00:00:00Z", "2026-12-06T09:30:00Z", "B"),
        ]
        decision = resolve_source_mode(CLINIC, "lagomorph", sparse, cfg)
        self.assertEqual(decision.mode, MODE_GROUP_SHARED_FIRST_VISIT)
        mature = [
            ClinicRepurchaseRecord(f"R{i}", CLINIC, "lagomorph", f"S{i}", 8, 3,
                                   "2026-11-01T00:00:00Z", "2026-12-06T09:30:00Z", "B")
            for i in range(3)
        ]
        decision2 = resolve_source_mode(CLINIC, "lagomorph", mature, cfg)
        self.assertEqual(decision2.mode, MODE_OWN_CLINIC_REPURCHASE)
        self.assertTrue(decision2.mature)


class _RabbitPrescription:
    """Minimal PrescriptionRequest stand-in for pure policy calls."""

    prescription_id = "RX-TEST-POLICY"
    clinic_id = CLINIC
    submitted_at = "2026-12-06T08:30:00Z"
    patient_label = ""
    query = _rabbit_query()


class TestFirstVisitCliArtifacts(unittest.TestCase):
    def test_cli_first_visit_writes_report_and_source_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["first-visit", "--export-dir", tmp])
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["mode"], "first-visit-scenario")
            checks = report["checks"]
            self.assertTrue(checks["step2_retry_idempotent"]["no_new_ledger_row"])
            self.assertTrue(checks["step2_retry_idempotent"]["same_snapshot_hash"])
            self.assertTrue(checks["step3_late_backfill"]["delivered_list_unchanged"])
            self.assertTrue(
                checks["step4_future_new_orders_switch_to_own"]["ledger_count_matches_three_new_prescriptions"]
            )
            md_path = Path(tmp) / "首诊合规推荐清单_来源说明.md"
            self.assertTrue(md_path.is_file())
            markdown = md_path.read_text(encoding="utf-8")
            self.assertIn("共享热度在首诊中的作用", markdown)
            self.assertIn("RX-LAG-DENTAL-01", markdown)
            self.assertIn("FV_EXCLUDE_POPULARITY_ONLY_NO_CLINICAL_TRACE", markdown)
            self.assertIn("流程不变量验证", markdown)
            for name in [
                "RX-FV-20261206-RAB-001_首诊推荐清单.json",
                "RX-FV-20261206-RAB-002_本院复购新单.json",
                "RX-FV-20261206-RAB-003_兔泌尿新单.json",
                "first_visit_scenario_report.json",
            ]:
                self.assertTrue((Path(tmp) / name).is_file(), name)

    def test_cli_single_request_delivers_idempotently_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            req_path = Path(tmp) / "req.json"
            req_path.write_text(
                json.dumps(RAB_REQUESTS[0].to_dict(), ensure_ascii=False), encoding="utf-8"
            )
            export_path = Path(tmp) / "one_list.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "first-visit", "--request", str(req_path),
                    "--export-path", str(export_path),
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["prescription_id"], RAB_REQUESTS[0].prescription_id)
            self.assertEqual(payload["source_mode"], MODE_GROUP_SHARED_FIRST_VISIT)
            self.assertTrue(export_path.is_file())
            exported = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertEqual(exported["snapshot_hash"], payload["snapshot_hash"])


if __name__ == "__main__":
    unittest.main()
