"""Source explanations and human-readable compliance recommendation rendering (Chinese)."""

from __future__ import annotations

from typing import Any, Sequence

from pet_rx_recall.first_visit_sourcing.contracts import (
    MODE_GROUP_SHARED_FIRST_VISIT,
    MODE_OWN_CLINIC_REPURCHASE,
    ROLE_CLINICAL_ANCHOR,
    ROLE_GROUP_POPULARITY_SUPPLEMENT,
    ROLE_OWN_CLINIC_REPURCHASE,
    FirstVisitRecommendation,
    RecommendedOffer,
)
from pet_rx_recall.first_visit_sourcing.policy import SelectedSlot


def build_evidence_sources(
    slot: SelectedSlot,
    *,
    mode: str,
    popularity_epoch_dict: dict[str, Any] | None,
) -> tuple[dict[str, Any], ...]:
    """Structured provenance entries attached to every delivered offer."""
    cand = slot.candidate
    sources: list[dict[str, Any]] = []

    # 1) Clinical symptom BM25 evidence (always present as the safety backbone)
    sources.append(
        {
            "source_type": "clinical_symptom_bm25",
            "channel": "symptom_bm25",
            "role_in_decision": "临床证据（排序主依据之一）",
            "raw_score": round(cand.bm25_raw, 6),
            "matched_symptoms": list(cand.matched_symptoms),
            "matched_count": len(cand.matched_symptoms),
            "interpretation": (
                f"病症词命中 {len(cand.matched_symptoms)} 项："
                + ("、".join(cand.matched_symptoms) if cand.matched_symptoms else "无直接命中")
            ),
        }
    )

    # 2) Nutrient semantic evidence
    sources.append(
        {
            "source_type": "clinical_nutrient_semantic",
            "channel": "nutrient_semantic",
            "role_in_decision": "临床营养方向证据（余弦相似度）",
            "cosine_similarity": round(cand.nutrient_cosine, 6),
            "interpretation": f"查询目标营养向量与处方粮营养向量余弦相似度 {cand.nutrient_cosine:.3f}",
        }
    )

    # 3) Behavioral signal actually used by the resolved mode
    if mode == MODE_GROUP_SHARED_FIRST_VISIT and cand.group_signal is not None:
        sig = cand.group_signal
        sources.append(
            {
                "source_type": "group_shared_popularity",
                "channel": "group_popularity",
                "role_in_decision": "首诊受限覆盖补充信号（不参与临床锚点排序，受席位/占比上限约束）",
                "epoch_id": popularity_epoch_dict.get("popularity_epoch_id") if popularity_epoch_dict else None,
                "window_days": popularity_epoch_dict.get("window_days") if popularity_epoch_dict else None,
                "source_name": popularity_epoch_dict.get("source_name") if popularity_epoch_dict else "集团共享数据平台",
                "source_code": popularity_epoch_dict.get("source_code") if popularity_epoch_dict else "GROUP_SHARED_POPULARITY",
                "group_repurchase_count": sig.group_repurchase_count,
                "group_order_count": sig.group_order_count,
                "active_campus_count": sig.active_campus_count,
                "popularity_rank": sig.popularity_rank,
                "disclaimer": popularity_epoch_dict.get("disclaimer", "") if popularity_epoch_dict else "",
            }
        )
    elif mode == MODE_OWN_CLINIC_REPURCHASE and cand.own_aggregate is not None:
        agg = cand.own_aggregate
        sources.append(
            {
                "source_type": "own_clinic_repurchase",
                "channel": "clinic_repurchase_own",
                "role_in_decision": "本院该物种复购行为信号（成熟后主导新单排序）",
                "clinic_id": agg.clinic_id,
                "total_repurchase_count": agg.total_repurchase_count,
                "total_order_count": agg.total_order_count,
                "record_count": agg.record_count,
                "source_batches": list(agg.source_batches),
                "event_window": [agg.event_window_start, agg.event_window_end],
                "affinity": round(agg.affinity, 6),
            }
        )

    # 4) Compliance gate provenance (M3 permit / M4 quarantine / M5 lots)
    comp = cand.offer
    depots = [
        {
            "depot_id": line.get("depot_id"),
            "lot_code": line.get("lot_code"),
            "region_code": line.get("region_code"),
            "allocated_units": line.get("allocated_units"),
        }
        for line in comp.allocations
    ]
    sources.append(
        {
            "source_type": "compliance_gate",
            "channel": "M3_permit_M4_quarantine_M5_lot",
            "role_in_decision": "合规放行依据（批文+疫区+仓批效期/配额）",
            "permit_decision": comp.permit_decision,
            "winning_permit_id": comp.winning_permit_id,
            "requires_vet_rx": comp.requires_vet_rx,
            "quarantine_epoch_id": comp.quarantine_epoch_id,
            "allocated_units": comp.allocated_units,
            "depot_allocations": depots,
        }
    )
    return tuple(sources)


def build_offer_note_zh(
    slot: SelectedSlot,
    *,
    mode: str,
) -> str:
    """One-line Chinese source explanation for a delivered offer."""
    cand = slot.candidate
    grade_zh = {
        "STRONG_CLINICAL": "临床证据强",
        "MODERATE_CLINICAL": "临床证据中等",
        "WEAK_CLINICAL_UNCERTAIN": "临床把握不足（不确定）",
        "NO_CLINICAL_TRACE": "无临床痕迹",
    }[cand.grade.tier]
    base = (
        f"{grade_zh}（综合临床分 {cand.grade.clinical_score:.2f}，"
        f"病症命中 {len(cand.matched_symptoms)} 项、营养余弦 {cand.nutrient_cosine:.2f}）"
    )
    compliance = (
        f"批文 {cand.offer.winning_permit_id or cand.offer.permit_decision} 放行"
        + ("、须凭执业兽医电子处方" if cand.offer.requires_vet_rx else "")
        + f"，疫区版本 {cand.offer.quarantine_epoch_id}、跨仓配额 {cand.offer.allocated_units} 件已守恒分配"
    )

    if slot.role == ROLE_CLINICAL_ANCHOR:
        if mode == MODE_OWN_CLINIC_REPURCHASE and cand.own_aggregate is not None:
            behavior = (
                f"本院复购 {cand.own_aggregate.total_repurchase_count} 件/"
                f"{cand.own_aggregate.total_order_count} 单（批次 {','.join(cand.own_aggregate.source_batches)}）"
            )
            return f"临床锚点：{base}；{behavior} 参与本院复购排序；{compliance}。"
        return f"临床证据主锚点，按临床证据排序（共享热度不参与锚点排序）：{base}；{compliance}。"

    if slot.role == ROLE_GROUP_POPULARITY_SUPPLEMENT:
        sig = cand.group_signal
        heat = (
            f"集团共享热度 {sig.group_repurchase_count} 件/覆盖 {sig.active_campus_count} 院区/"
            f"热度排名第 {sig.popularity_rank}"
            if sig
            else "集团共享热度"
        )
        return (
            f"集团共享热度补充位（{heat}；本批补充席位与占比受政策上限约束，且排在全部临床锚点之后）："
            f"{base}；该候选临床把握不足，已显式标注为不确定补充，须执业兽医复核并凭处方使用；{compliance}。"
        )

    if slot.role == ROLE_OWN_CLINIC_REPURCHASE:
        agg = cand.own_aggregate
        return (
            f"本院复购主导排序：{base}；本院该物种累计复购 {agg.total_repurchase_count} 件/"
            f"{agg.total_order_count} 单/{agg.record_count} 条记录（{agg.event_window_start}~{agg.event_window_end}，"
            f"批次 {','.join(agg.source_batches)}）；{compliance}。"
        )

    return f"{base}；{compliance}。"


def build_source_statement_zh(rec: FirstVisitRecommendation) -> str:
    """Top-level provenance statement for the delivered list."""
    mode_zh = (
        "本院复购成熟模式：新单排序改用 CLINIC-NEW-01 本院该物种复购记录，集团共享热度退出排序。"
        if rec.source_mode == MODE_OWN_CLINIC_REPURCHASE
        else "首诊冷启动模式：本院该物种复购未成熟，集团共享热度仅作为受限覆盖补充——"
        "所有清单条目均先过临床痕迹硬门与 M3/M4/M5 合规门；临床 STRONG/MODERATE 候选为排序主锚点，"
        "共享热度只能把临床把握不足但仍有证据痕迹的候选补入有限席位（最多 2 席、占比≤40%、一律排在锚点之后），"
        "零临床痕迹的高热度 SKU 一律排除。"
    )
    epochs = rec.compliance_epochs
    return (
        f"本清单为处方 {rec.prescription_id}（{rec.clinic_id} / {rec.species}）的已交付不可变快照，"
        f"策略版本 {rec.policy_version}，快照指纹 {rec.snapshot_hash[:16]}…。{mode_zh}"
        f"合规基线：批文版本 {epochs.get('permit_epoch_id', '?')}、"
        f"疫区版本 {epochs.get('quarantine_epoch_id', '?')}；"
        f"候选守恒对账 run={rec.audit.get('ledger_run_id', '?')}、"
        f"ledger_hash={str(rec.audit.get('ledger_hash', ''))[:16]}…、conserved={rec.audit.get('conserved')}。"
        "迟到补录只影响入库之后的新处方，不改写本快照；同一处方重试返回本同一清单且不新增对账记录。"
    )


def render_recommendation_markdown(rec: FirstVisitRecommendation) -> str:
    """Render the deliverable compliance list with source notes as Markdown."""
    lines: list[str] = []
    lines.append(f"# 首诊合规推荐清单 · 来源说明")
    lines.append("")
    lines.append(f"- 处方号：`{rec.prescription_id}`")
    lines.append(f"- 院区：`{rec.clinic_id}`　物种：`{rec.species}`　患宠标签：{rec.patient_label or '—'}")
    lines.append(f"- 查询：`{rec.query_id}`　提交时间（UTC）：{rec.submitted_at}")
    lines.append(f"- 交付状态：{rec.delivery_status}（replay={rec.replay}，缓存状态={rec.cache_status}）")
    lines.append(f"- 来源模式：**{rec.source_mode}**")
    lines.append(f"- 策略版本：`{rec.policy_version}`　快照指纹：`{rec.snapshot_hash}`")
    lines.append(f"- 输入状态指纹：`{rec.input_state_hash}`")
    lines.append("")
    lines.append("## 一、共享热度在首诊中的作用（系统裁定）")
    lines.append("")
    md = rec.mode_decision
    lines.append(f"- 模式判定：`{md.get('reason_code')}` — {md.get('reason_zh', '')}")
    pe = rec.popularity_epoch or {}
    if pe:
        lines.append(
            f"- 集团共享热度来源：{pe.get('source_name')}（`{pe.get('popularity_epoch_id')}`，"
            f"近 {pe.get('window_days')} 天，覆盖 {pe.get('coverage', {}).get('campus_count', '?')} 个院区）"
        )
        lines.append(f"- 热度数据声明：{pe.get('disclaimer', '')}")
    lines.append(
        "- 裁定规则：① 临床证据（病症 BM25 + 营养语义）是排序主锚点，共享热度不得越过或改写锚点顺序；"
        "② 共享热度只能为临床定级 WEAK（把握不足）但仍有临床痕迹的候选提供补充席位，"
        "上限 2 席且补充占比≤40%，并强制标注“临床不确定、须兽医复核”；"
        "③ 零临床痕迹的纯热度候选硬排除；④ 本院该物种复购达到成熟阈值后，后续新单切换为本院复购信号，"
        "集团热度退出排序；⑤ 已交付清单为不可变快照，迟到补录只作用于之后的新单；"
        "同一处方重试返回同一清单且不新增对账记录。"
    )
    lines.append("")
    lines.append("## 二、合规推荐清单（带来源说明）")
    lines.append("")
    if not rec.offers:
        lines.append("> 本次没有可放行的合规候选（可能为 OOD 拒识或全部被合规门拦截）。")
    for offer in rec.offers:
        lines.append(f"### {offer.rank}. {offer.diet_name}（`{offer.sku_id}`）")
        lines.append("")
        lines.append(
            f"- 来源角色：**{offer.source_role}** / 区块 `{offer.selection_block}`；"
            f"临床分级：`{offer.clinical_tier}`；临床分：{offer.clinical_score:.4f}；"
            f"政策排序分：{offer.policy_rank_score:.4f}"
        )
        lines.append(
            f"- 合规：批文裁决 `{offer.compliance.get('permit_decision')}`"
            f"（{offer.compliance.get('winning_permit_id')}）；"
            f"须执业兽医处方：{'是' if offer.vet_review_required else '否'}；"
            f"疫区版本 `{offer.compliance.get('quarantine_epoch_id')}`；"
            f"配额分配 {offer.compliance.get('allocated_units')} 件"
        )
        lines.append(f"- 来源说明：{offer.source_note_zh}")
        lines.append("- 结构化来源：")
        for src in offer.evidence_sources:
            stype = src.get("source_type")
            if stype == "clinical_symptom_bm25":
                lines.append(
                    f"  - 临床病症通道 `symptom_bm25`：raw={src['raw_score']}，"
                    f"命中 {src['matched_count']} 词（{', '.join(src['matched_symptoms']) or '无'}）"
                )
            elif stype == "clinical_nutrient_semantic":
                lines.append(
                    f"  - 临床营养通道 `nutrient_semantic`：余弦={src['cosine_similarity']}"
                )
            elif stype == "group_shared_popularity":
                lines.append(
                    f"  - 集团共享热度 `{src['epoch_id']}`（{src['source_name']}，近{src['window_days']}天）："
                    f"复购 {src['group_repurchase_count']} 件 / 订单 {src['group_order_count']} / "
                    f"覆盖 {src['active_campus_count']} 院区 / 热度排名 {src['popularity_rank']}；"
                    f"用途：{src['role_in_decision']}"
                )
            elif stype == "own_clinic_repurchase":
                lines.append(
                    f"  - 本院复购 `{src['clinic_id']}`：{src['total_repurchase_count']} 件 / "
                    f"{src['total_order_count']} 单 / {src['record_count']} 条；"
                    f"批次 {', '.join(src['source_batches'])}；事件窗 {src['event_window'][0]} ~ {src['event_window'][1]}；"
                    f"亲和度 {src['affinity']}"
                )
            elif stype == "compliance_gate":
                depots = "; ".join(
                    f"{d['depot_id']}/{d['lot_code']}→{d['allocated_units']}件"
                    for d in src.get("depot_allocations", [])
                )
                lines.append(
                    f"  - 合规门 `{src['channel']}`：{src['permit_decision']} / "
                    f"{src['quarantine_epoch_id']} / 仓批分配 [{depots}]"
                )
        lines.append("")
    lines.append("## 三、政策筛查与拦截明细（透明留痕）")
    lines.append("")
    if rec.screening:
        lines.append("| SKU | 名称 | 裁定码 | 临床分级 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for item in rec.screening:
            lines.append(
                f"| `{item.sku_id}` | {item.diet_name} | `{item.decision_code}` | "
                f"{item.clinical_tier} | {item.reason_zh} |"
            )
        lines.append("")
    if rec.blocked_items:
        lines.append("### 合规门拦截（M3/M4/M5）")
        lines.append("")
        for blk in rec.blocked_items:
            lines.append(
                f"- `{blk.get('sku_id')}` {blk.get('diet_name')}："
                f"阶段 {blk.get('block_stage')} / 码 `{blk.get('block_code')}` — {blk.get('reason')}"
            )
        lines.append("")
    lines.append("## 四、候选守恒与对账")
    lines.append("")
    funnel = rec.funnel
    lines.append(
        f"- 政策漏斗：合规门通过 {funnel.get('gate_passed', 0)} 款 → "
        f"临床锚点 {funnel.get('clinical_anchors', funnel.get('clinically_qualified', 0))} / "
        f"补充入选 {funnel.get('supplements_selected', 0)} / "
        f"最终交付 {funnel.get('policy_selected', len(rec.offers))} 款；政策筛查 {funnel.get('policy_screened', 0)} 款。"
    )
    aud = rec.audit
    lines.append(
        f"- M7 对账：run_id=`{aud.get('ledger_run_id')}`，recalled={aud.get('recalled_count')}，"
        f"compliant={aud.get('compliant_count')}，blocked={aud.get('blocked_count')}，"
        f"conserved={aud.get('conserved')}，ledger_hash=`{aud.get('ledger_hash')}`。"
    )
    lines.append("")
    lines.append(f"> 来源声明：{rec.source_statement_zh}")
    lines.append("")
    return "\n".join(lines)
