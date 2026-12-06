"""Campus new-campus first-visit narrative runner.

Executes the exact business sequence from the task:

1. New campus CLINIC-NEW-01 has no lagomorph own-repurchase -> first rabbit
   prescription is delivered in GROUP_SHARED_FIRST_VISIT mode with the bounded
   shared-popularity supplement policy and source-annotated compliance list.
2. Retrying the same prescription returns the identical snapshot and adds no
   reconciliation ledger row.
3. A late backfill batch of lagomorph repurchase records is ingested; the
   already-delivered list hash stays untouched.
4. Subsequent new prescriptions resolve to OWN_CLINIC_REPURCHASE mode and use
   the campus's own records.
5. All artifacts (JSON lists + Chinese source-notes Markdown + scenario report)
   are atomically written to the export directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pet_rx_recall.api import PetRxRuntime
from pet_rx_recall.core.vet_store_db import atomic_write_json
from pet_rx_recall.first_visit_sourcing.contracts import PrescriptionRequest


SCENARIO_FILE = "first_visit_prescriptions.json"
BACKFILL_FILE = "clinic_repurchase_backfill_lagomorph.json"
HEADLINE_MD = "首诊合规推荐清单_来源说明.md"
REPORT_JSON = "first_visit_scenario_report.json"


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return dict(json.load(handle))


def run_campus_first_visit_scenario(
    runtime: PetRxRuntime,
    export_dir: str | Path = "exports/first_visit",
) -> dict[str, Any]:
    """Run the narrative against a wired runtime and write the compliance deliverables."""
    svc = runtime.first_visit_svc
    if svc is None:
        raise RuntimeError("FirstVisitRecommendationService is not wired in runtime")
    out_dir = Path(export_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    scenario_doc = _load_json(runtime.data_dir / SCENARIO_FILE)
    raw_prescriptions = scenario_doc["prescriptions"]
    requests = [PrescriptionRequest.from_dict(item) for item in raw_prescriptions]
    req1, req2, req3 = requests[0], requests[1], requests[2]

    checks: dict[str, Any] = {}
    ledger_before = svc.state_store.count_audit_ledger_rows()

    # Step 1: first visit in group-shared cold-start mode.
    rec1 = svc.deliver(req1, delivered_at=req1.submitted_at)
    checks["step1_first_delivery"] = {
        "prescription_id": req1.prescription_id,
        "delivery_status": rec1.delivery_status,
        "source_mode": rec1.source_mode,
        "snapshot_hash": rec1.snapshot_hash,
        "offer_skus": [o.sku_id for o in rec1.offers],
        "offer_roles": [o.source_role for o in rec1.offers],
        "screening_codes": [s.decision_code for s in rec1.screening],
        "ledger_run_id": rec1.audit["ledger_run_id"],
        "audit_conserved": rec1.audit["conserved"],
        "ledger_rows_after_first": svc.state_store.count_audit_ledger_rows(),
    }

    # Step 2: same prescription retry -> identical list, no new reconciliation row.
    ledger_after_first = svc.state_store.count_audit_ledger_rows()
    replay1 = svc.deliver(req1, delivered_at=req1.submitted_at)
    stored_after_replay = svc.get_delivery(req1.prescription_id)
    checks["step2_retry_idempotent"] = {
        "replay_flag": replay1.replay,
        "delivery_status": replay1.delivery_status,
        "cache_status": replay1.cache_status,
        "same_snapshot_hash": replay1.snapshot_hash == rec1.snapshot_hash,
        "same_offer_sequence": [o.to_dict() for o in replay1.offers] == [o.to_dict() for o in rec1.offers],
        "ledger_rows_before_retry": ledger_after_first,
        "ledger_rows_after_retry": svc.state_store.count_audit_ledger_rows(),
        "no_new_ledger_row": svc.state_store.count_audit_ledger_rows() == ledger_after_first,
        "delivery_events": svc.state_store.list_delivery_events(req1.prescription_id),
        "stored_snapshot_hash_unchanged": stored_after_replay is not None
        and stored_after_replay.get("_stored_snapshot_hash") == rec1.snapshot_hash,
    }

    # Step 3: late backfill ingestion (records carry older event_time, later ingested_at).
    backfill_doc = _load_json(runtime.data_dir / BACKFILL_FILE)
    ingest_result = svc.ingest_repurchase_records(backfill_doc["records"])
    snapshot_after_backfill = svc.get_delivery(req1.prescription_id)
    checks["step3_late_backfill"] = {
        "batch_id": backfill_doc.get("batch_id"),
        "ingest_result": ingest_result,
        "delivered_list_hash_after_backfill": (
            snapshot_after_backfill.get("_stored_snapshot_hash") if snapshot_after_backfill else None
        ),
        "delivered_list_unchanged": (
            snapshot_after_backfill is not None
            and snapshot_after_backfill.get("_stored_snapshot_hash") == rec1.snapshot_hash
            and [o["sku_id"] for o in snapshot_after_backfill["offers"]] == [o.sku_id for o in rec1.offers]
        ),
        "rec1_mode_still_frozen": snapshot_after_backfill is not None
        and snapshot_after_backfill.get("source_mode") == rec1.source_mode,
    }

    # A retry after backfill must still return the frozen list and still add no ledger row.
    replay1b = svc.deliver(req1, delivered_at=req1.submitted_at)
    checks["step3b_retry_after_backfill"] = {
        "same_snapshot_hash": replay1b.snapshot_hash == rec1.snapshot_hash,
        "replay_flag": replay1b.replay,
        "ledger_rows_after_second_retry": svc.state_store.count_audit_ledger_rows(),
        "no_new_ledger_row": svc.state_store.count_audit_ledger_rows() == ledger_after_first,
    }

    # Step 4: subsequent NEW orders use own-clinic repurchase.
    rec2 = svc.deliver(req2, delivered_at=req2.submitted_at)
    rec3 = svc.deliver(req3, delivered_at=req3.submitted_at)
    checks["step4_future_new_orders_switch_to_own"] = {
        "rec2": {
            "prescription_id": req2.prescription_id,
            "source_mode": rec2.source_mode,
            "mode_reason_code": rec2.mode_decision["reason_code"],
            "metrics": rec2.mode_decision["metrics"],
            "offer_skus": [o.sku_id for o in rec2.offers],
            "offer_roles": [o.source_role for o in rec2.offers],
            "behavior_signal_kinds": [o.behavior_signal.get("signal_kind") for o in rec2.offers],
            "audit_conserved": rec2.audit["conserved"],
        },
        "rec3": {
            "prescription_id": req3.prescription_id,
            "source_mode": rec3.source_mode,
            "offer_skus": [o.sku_id for o in rec3.offers],
            "offer_roles": [o.source_role for o in rec3.offers],
            "top_offer": rec3.offers[0].to_dict() if rec3.offers else None,
            "audit_conserved": rec3.audit["conserved"],
        },
        "ledger_rows_total": svc.state_store.count_audit_ledger_rows(),
        "expected_ledger_rows": ledger_before + 3,
        "ledger_count_matches_three_new_prescriptions": svc.state_store.count_audit_ledger_rows()
        == ledger_before + 3,
    }

    # Step 5: write artifacts.
    artifacts: dict[str, Any] = {}
    artifact_specs = [
        (f"{req1.prescription_id}_首诊推荐清单.json", rec1.to_dict()),
        (f"{req2.prescription_id}_本院复购新单.json", rec2.to_dict()),
        (f"{req3.prescription_id}_兔泌尿新单.json", rec3.to_dict()),
    ]
    for filename, payload in artifact_specs:
        target = out_dir / filename
        artifacts[filename] = atomic_write_json(target, payload)

    markdown = svc.render_markdown(rec1)
    verification_appendix = _render_verification_appendix(checks)
    headline_md_path = out_dir / HEADLINE_MD
    headline_md_path.write_text(markdown + verification_appendix, encoding="utf-8")
    artifacts[HEADLINE_MD] = None

    report = {
        "mode": "first-visit-scenario",
        "clinic_id": scenario_doc.get("clinic_id"),
        "policy": svc.policy_overview(),
        "checks": checks,
        "recommendations": [
            rec1.to_dict(),
            rec2.to_dict(),
            rec3.to_dict(),
        ],
        "artifacts": {
            **{name: str(out_dir / name) for name, _ in artifact_specs},
            HEADLINE_MD: str(headline_md_path),
            REPORT_JSON: str(out_dir / REPORT_JSON),
        },
        "artifact_sha256": artifacts,
    }
    report_path = out_dir / REPORT_JSON
    report["artifact_sha256"][REPORT_JSON] = atomic_write_json(report_path, report)
    return report


def _render_verification_appendix(checks: dict[str, Any]) -> str:
    s2 = checks["step2_retry_idempotent"]
    s3 = checks["step3_late_backfill"]
    s3b = checks["step3b_retry_after_backfill"]
    s4 = checks["step4_future_new_orders_switch_to_own"]
    lines = [
        "",
        "## 五、流程不变量验证（本次运行实测）",
        "",
        "| 不变量 | 结果 |",
        "|---|---|",
        f"| 首诊模式为集团共享热度受限补充 | `{checks['step1_first_delivery']['source_mode']}`；"
        f"清单 {checks['step1_first_delivery']['offer_skus']} |",
        f"| 同一处方重试返回同一清单 | snapshot_hash 一致={s2['same_snapshot_hash']}；"
        f"逐条目一致={s2['same_offer_sequence']}；replay={s2['replay_flag']} |",
        f"| 重试不新增对账记录 | 重试前 {s2['ledger_rows_before_retry']} 行 → 重试后 "
        f"{s2['ledger_rows_after_retry']} 行；no_new_ledger_row={s2['no_new_ledger_row']} |",
        f"| 迟到补录不改写已交付清单 | 补录后哈希不变={s3['delivered_list_unchanged']} |",
        f"| 补录后重试仍返回旧快照且无新台账 | 哈希一致={s3b['same_snapshot_hash']}；"
        f"无新台账={s3b['no_new_ledger_row']} |",
        f"| 物种复购成熟后新单改用本院复购 | RAB-002 模式=`{s4['rec2']['source_mode']}`；"
        f"信号来源={s4['rec2']['behavior_signal_kinds']} |",
        f"| 三张处方各一条对账记录（重试不新增） | 台账总行数={s4['ledger_rows_total']}；"
        f"符合预期={s4['ledger_count_matches_three_new_prescriptions']} |",
        "",
    ]
    return "\n".join(lines)


def run_cli_first_visit(
    db_path: str = ":memory:",
    data_dir: str | None = None,
    export_dir: str = "exports/first_visit",
) -> dict[str, Any]:
    """Bootstrap a runtime and execute the scenario (used by the CLI)."""
    runtime = PetRxRuntime.bootstrap(db_path=db_path, data_dir=data_dir)
    try:
        return run_campus_first_visit_scenario(runtime, export_dir=export_dir)
    finally:
        runtime.close()
