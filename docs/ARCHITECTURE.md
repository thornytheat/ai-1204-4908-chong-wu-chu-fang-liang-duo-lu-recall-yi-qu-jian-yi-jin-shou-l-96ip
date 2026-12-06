# 架构与核心设计 · pet_rx_recall · 宠物处方粮多路召回与疫区检疫禁售联动

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：以宠主病症/体重/物种检索需求为输入，结合兽药处方粮批文台账与疫区检疫限运清单，完成三路异构召回（病症 BM25 倒排 + 营养配方余弦语义 + 诊疗复购协同）、分位数/RRF 校准融合与 IPS 曝光纠偏、温度缩放与能量 OOD 拒识、批文优先级与生效窗重叠拦截、疫区版本变更驱动的缓存失效、最大余额法跨仓配额守恒分配以及 SQLite WAL 台账对账。
- **业务场景**：宠物医疗电商检索与合规履约工程师验证多路召回在极端 Logits、通道量纲畸变、异宠 OOD 检索、批文规则冲突、疫区清单切换及跨仓尾差分配下的数值稳健性与候选取向守恒。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `病症多路召回与安全评测` | 按宠主病症、体重分档与物种执行三路召回并输出空态安全指标 | `src/pet_rx_recall/symptom_channel_recall/multi_channel_retriever.py` `src/pet_rx_recall/symptom_channel_recall/contracts.py` `src/pet_rx_recall/symptom_channel_recall/service.py` | `tests/test_symptom_channel_recall.py` |
| `异构分数校准融合与 OOD 拒识` | 执行分位数/RRF 融合、IPS 纠偏、温度缩放校准与极端 Logits 稳定聚合 | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py` `src/pet_rx_recall/diet_score_calibrator/contracts.py` `src/pet_rx_recall/diet_score_calibrator/service.py` | `tests/test_diet_score_calibrator.py` |
| `兽药批文核验与冲突裁决` | 校验批文半开生效窗重叠并按显式优先级规则裁决放行或停售 | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py` `src/pet_rx_recall/vet_permit_checker/contracts.py` `src/pet_rx_recall/vet_permit_checker/service.py` | `tests/test_vet_permit_checker.py` |
| `疫区检疫限运门禁与版本管理` | 校验区域层级无环 DAG、发布疫区限运版本并生成上游缓存失效指纹 | `src/pet_rx_recall/quarantine_region_gate/quarantine_registry.py` `src/pet_rx_recall/quarantine_region_gate/contracts.py` `src/pet_rx_recall/quarantine_region_gate/service.py` | `tests/test_quarantine_region_gate.py` |
| `仓批效期拦截与配额守恒分配` | 联动活跃疫区版本拦截近效期/疫区仓批，按最大余额法守恒分摊库存 | `src/pet_rx_recall/warehouse_lot_guard/lot_quota_engine.py` `src/pet_rx_recall/warehouse_lot_guard/contracts.py` `src/pet_rx_recall/warehouse_lot_guard/service.py` | `tests/test_warehouse_lot_guard.py` |
| `可履约处方粮清单组装与缓存联动` | 汇总批文/疫区/仓批结果，在上游版本哈希变化时自动失效旧缓存并重算 | `src/pet_rx_recall/pet_offer_assembler/offer_synthesizer.py` `src/pet_rx_recall/pet_offer_assembler/contracts.py` `src/pet_rx_recall/pet_offer_assembler/service.py` | `tests/test_pet_offer_assembler.py` |
| `召回与停售拦截对账台账` | 校验候选守恒与仓批配额一致，写入 SQLite WAL 并执行原子 JSON 导出 | `src/pet_rx_recall/vet_recall_audit/reconcile_ledger.py` `src/pet_rx_recall/vet_recall_audit/contracts.py` `src/pet_rx_recall/vet_recall_audit/service.py` | `tests/test_vet_recall_audit.py` |
| `新院区首诊来源治理（M8）` | 裁定集团共享热度的受限补充角色、院区×物种复购成熟后切换本院复购、不可变处方快照、迟到补录只影响新单、同处方重试幂等且不新增对账 | `src/pet_rx_recall/first_visit_sourcing/policy.py` `src/pet_rx_recall/first_visit_sourcing/service.py` `src/pet_rx_recall/first_visit_sourcing/state_store.py` `src/pet_rx_recall/first_visit_sourcing/reporting.py` `src/pet_rx_recall/first_visit_sourcing/scenario.py` | `tests/test_first_visit_sourcing.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一 SKU 同时命中全国撤销批文与旧省厅有效批文：显式规则优先级格表 + 确定性 `permit_id` 决胜 + 完整冲突记录 | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py:88` | `tests/test_vet_permit_checker.py::TestVetPermitChecker::test_rule_priority_order_invariance_revocation_beats_active` |
| INV-02 | 10 件处方粮均分到 3 个等权重仓库或高权重仓触发库存上限：逐仓容量封顶注水 + 最大余额法整数分摊并断言总和精确守恒 | `src/pet_rx_recall/warehouse_lot_guard/lot_quota_engine.py:24` | `tests/test_warehouse_lot_guard.py::TestWarehouseLotGuard::test_largest_remainder_exact_conservation_on_equal_thirds` |
| INV-03 | 换证过渡期同一 SKU 两条批文生效区间存在交叉重叠：严格半开区间 `[valid_from, valid_until)` 重叠扫描并输出 `WINDOW_OVERLAP_CONFLICT` 拦截 | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py:29` | `tests/test_vet_permit_checker.py::TestVetPermitChecker::test_overlapping_effective_window_detected_and_blocked` |
| INV-04 | 极端通道聚合 Logits 达到 `±350` 或 `±500`：`stable_logsumexp` 与 `stable_softmax` 平移扣除局部最大值，与高精度 Decimal 参考误差 `<1e-6` | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:20` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_extreme_logits_logsumexp_and_softmax_decimal_parity` |
| INV-05 | 零命中查询、空标注正例集或全负样本桶评测：显式区分 `EMPTY_GROUND_TRUTH_AND_ZERO_HITS`、`ALL_NEGATIVE_BUCKET`、`ZERO_HITS` 三态并计数 | `src/pet_rx_recall/symptom_channel_recall/multi_channel_retriever.py:175` | `tests/test_symptom_channel_recall.py::TestSymptomChannelRecall::test_empty_ground_truth_and_zero_hits_no_zero_division` |
| INV-06 | 未校准过自信 Logits 直接放行，异宠（如蝾螈）或生僻病症给出高置信推荐：验证集 NLL 最小化温度缩放降低 ECE，并结合物种支持、词表覆盖率与能量阈值触发 `OOD_REJECTED` | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:93` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_temperature_scaling_reduces_calibration_ece` |
| INV-07 | 某路召回原始分被放大 500 倍且忽略历史首屏曝光位置偏置：经验分位数与 RRF 秩融合保证正向单调缩放完全不变，并引入 IPS 逆倾向加权纠偏尾部项 | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:170` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_channel_scale_distortion_500x_preserves_order` |
| INV-08 | 上游疫区限运清单或兽药批文版本更新后，旧召回缓存仍被静默复用，或行政区层级存在环：发布前做区域 DAG 环检测；组装层以代码版本+策略哈希+批文版本哈希+疫区版本哈希联合键自动失效重算 | `src/pet_rx_recall/quarantine_region_gate/quarantine_registry.py:68` | `tests/test_pet_offer_assembler.py::TestPetOfferAssembler::test_quarantine_epoch_update_invalidates_stale_recall_cache` |
| INV-09 | 新院区首诊直接把集团共享热度纳入排序，别院高频粮（零临床痕迹的兔牙科粮热度第 1）被推到前面，或纯临床排使小物种仅余少数款：热度仅作 capped 后置补充轨（≤2 席、占比≤40%、临床痕迹硬门、强制兽医复核），临床锚点排序不受热度影响 | `src/pet_rx_recall/first_visit_sourcing/policy.py` | `tests/test_first_visit_sourcing.py::TestFirstVisitScenarioIntegration::test_first_visit_group_policy_anchors_first_capped_supplement_and_hard_excludes_heat_only` |
| INV-10 | 迟到的本院复购补录若实时重算，会改写已交付处方清单：处方交付即冻结 `prescription_recommendation_snapshots`（snapshot_hash），记录按 `ingested_at` 可见性截断，补录只作用于之后的新处方；成熟后新单切换 `OWN_CLINIC_REPURCHASE` | `src/pet_rx_recall/first_visit_sourcing/service.py` | `tests/test_first_visit_sourcing.py::TestFirstVisitScenarioIntegration::test_late_backfill_only_affects_future_new_orders` |
| INV-11 | 同一处方重试触发全链路重算并新增对账记录：`prescription_id` 幂等键命中快照即返回 `IDEMPOTENT_REPLAY` 同哈希同条目；每处方至多一条确定性 `fv-ledger-<prescription_id>` 台账行，快照 `INSERT OR IGNORE` 防并发 | `src/pet_rx_recall/first_visit_sourcing/service.py` `src/pet_rx_recall/first_visit_sourcing/state_store.py` | `tests/test_first_visit_sourcing.py::TestFirstVisitScenarioIntegration::test_retry_same_prescription_returns_identical_snapshot_without_new_ledger` |
